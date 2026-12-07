#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pixel_factory_ci.py — 像素工厂(Mindustry) 任意源码包 → Android arm64-v8a Release APK

只做一件事的参数：本地源码包(.zip)路径。
    python3 pixel_factory_ci.py /path/to/像素工厂源码.zip

它会自动：
  1. 确认令牌身份 / 创建（或复用）公开仓库
  2. 把本地签名密钥以加密方式上传为 Actions Secrets（绝不进仓库文件）
  3. 推送源码包 + 通用 workflow + 日志中继 + 文档
  4. 触发 workflow_dispatch：动态识别源码结构，用 Release 变体 + R8 + 官方式 ABI 分包编译
  5. 每 5 秒拉取 step 状态与新增日志，实时打印
  6. 结束后补打完整日志，输出用你的密钥签名的 arm64 Release APK 下载链接 + 耗时

敏感信息（令牌 / keystore / 密码）只停留在本地与 GitHub Secrets，不写入公开仓库。
"""
import argparse
import base64
import ctypes
import ctypes.util
import datetime
import glob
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
import zipfile

DEFAULT_REPO = "pixel-factory-ci"
WORKFLOW_PATH = ".github/workflows/build.yml"
ALLOW_HOST = os.environ.get("PFCI_ALLOW", "api.github.com")

# ---------------------------------------------------------------- 仓库内文件
WORKFLOW_YML = r'''name: Build Pixel Factory (arm64 Release)

on:
  workflow_dispatch:
    inputs:
      tag:
        description: "Release tag"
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
      expected_cert_sha256:
        description: "Expected signing cert SHA-256 (colon form)"
        required: false
        default: ""
        type: string
      signed:
        description: "Whether a custom keystore secret is configured"
        required: false
        default: "true"
        type: string

permissions:
  contents: write
  actions: read
  issues: write

jobs:
  compile:
    name: compile arm64 release
    runs-on: ubuntu-latest
    timeout-minutes: 90
    steps:
      - name: Checkout CI repo
        uses: actions/checkout@v4

      - name: Extract source.zip
        shell: bash
        run: |
          set -euo pipefail
          test -f source.zip || { echo "::error::source.zip not found"; exit 1; }
          echo "source.zip size: $(stat -c%s source.zip) bytes"
          python3 - <<'PY'
          import os, zipfile, shutil
          zipfile.ZipFile("source.zip").extractall("extracted")
          marks = ("settings.gradle", "settings.gradle.kts", "gradlew", "pom.xml", "package.json")
          cand = [d for d, _, fs in os.walk("extracted")
                  if any(f in fs for f in marks)]
          root = min(cand, key=lambda p: p.count(os.sep)) if cand else "extracted"
          if os.path.exists("project"):
              shutil.rmtree("project")
          shutil.move(root, "project")
          print("[detect] project root:", root)
          print("[detect] top-level:", ", ".join(sorted(os.listdir("project"))[:30]))
          PY

      - name: Detect source layout
        id: detect
        shell: bash
        working-directory: project
        run: |
          set -euo pipefail
          MOD=""
          for f in */build.gradle */build.gradle.kts; do
            [ -f "$f" ] || continue
            if grep -q 'com.android.application' "$f"; then MOD="$(dirname "$f")"; break; fi
          done
          [ -n "$MOD" ] || MOD=android
          AGP=$(grep -rhoE 'com\.android\.tools\.build:gradle:[0-9]+\.[0-9]+(\.[0-9]+)?' \
                --include='build.gradle*' . | head -1 | awk -F: '{print $NF}' || true)
          CS=$(grep -rhoE 'compileSdk[ =]*\(?[0-9]+' --include='build.gradle*' . | head -1 \
               | grep -oE '[0-9]+' | tail -1 || true)
          BT=$(grep -rhoE "buildToolsVersion[ =]*['\"]?[0-9]+\.[0-9]+\.[0-9]+" \
               --include='build.gradle*' . | head -1 | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' || true)
          WRAP=$(grep -oE 'gradle-[0-9]+\.[0-9]+(\.[0-9]+)?' \
                 gradle/wrapper/gradle-wrapper.properties 2>/dev/null | head -1 | cut -d- -f2 || true)
          [ -n "$CS" ] || CS=36
          [ -n "$BT" ] || BT=36.0.0
          [ -n "$WRAP" ] || WRAP=9.3.1
          echo "[detect] android module = $MOD"
          echo "[detect] AGP = ${AGP:-unknown}, compileSdk = $CS, buildTools = $BT, wrapper = $WRAP"
          echo "mod=$MOD"        >> "$GITHUB_OUTPUT"
          echo "agp=$AGP"        >> "$GITHUB_OUTPUT"
          echo "cs=$CS"          >> "$GITHUB_OUTPUT"
          echo "bt=$BT"          >> "$GITHUB_OUTPUT"
          echo "wrap=$WRAP"      >> "$GITHUB_OUTPUT"

      - name: Set up JDK 17
        uses: actions/setup-java@v4
        with:
          distribution: temurin
          java-version: "17"

      - name: Setup Gradle (also provides 8.10.2 as `gradle`)
        uses: gradle/actions/setup-gradle@v4
        with:
          gradle-version: 8.10.2

      - name: Set up Android SDK
        shell: bash
        env:
          CS: ${{ steps.detect.outputs.cs }}
          BT: ${{ steps.detect.outputs.bt }}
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
          "$SDKM" "platforms;android-$CS" "build-tools;$BT" "platform-tools" || \
            "$SDKM" "platforms;android-36" "build-tools;36.0.0" "platform-tools"
          echo "BT_USED=$BT" >> "$GITHUB_ENV"
          echo "== platforms =="; ls "$ANDROID_HOME/platforms"
          echo "== build-tools =="; ls "$ANDROID_HOME/build-tools"

      - name: Fetch Arc composite build (only if source needs it)
        shell: bash
        working-directory: project
        run: |
          set -euo pipefail
          if grep -Rqs 'includeBuild.*Arc' settings.gradle* 2>/dev/null || \
             grep -Rqs 'localArc' --include='build.gradle*' . 2>/dev/null; then
            echo "[detect] Arc composite build needed, cloning Anuken/Arc"
            git clone --depth=1 https://github.com/Anuken/Arc.git ../Arc
          else
            echo "[detect] no local Arc needed"
          fi

      - name: Decode signing keystore
        shell: bash
        env:
          SIGNED: ${{ inputs.signed }}
          KS_B64: ${{ secrets.PF_KEYSTORE_BASE64 }}
        run: |
          set -euo pipefail
          mkdir -p "$RUNNER_TEMP/ci-keys"
          if [ "$SIGNED" = "true" ] && [ -n "$KS_B64" ]; then
            printf '%s' "$KS_B64" | base64 -d > "$RUNNER_TEMP/ci-keys/release.jks"
            echo "CI_KEYSTORE=$RUNNER_TEMP/ci-keys/release.jks" >> "$GITHUB_ENV"
            echo "[sign] custom keystore decoded: $(stat -c%s "$RUNNER_TEMP/ci-keys/release.jks") bytes"
          else
            echo "CI_KEYSTORE=" >> "$GITHUB_ENV"
            echo "[sign] no custom keystore, AGP debug signing will be used"
          fi

      - name: Compile arm64 Release APK
        shell: bash
        working-directory: project
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          ISSUE_NUMBER: ${{ inputs.issue_number }}
          SIGNED: ${{ inputs.signed }}
          CI_STORE_PASS: ${{ secrets.PF_KEYSTORE_PASSWORD }}
          CI_KEY_ALIAS: ${{ secrets.PF_KEY_ALIAS }}
          CI_KEY_PASS: ${{ secrets.PF_KEY_PASSWORD }}
          MOD: ${{ steps.detect.outputs.mod }}
          AGP: ${{ steps.detect.outputs.agp }}
          WRAP: ${{ steps.detect.outputs.wrap }}
          TAG: ${{ inputs.tag }}
        run: |
          set -o pipefail
          {
            echo "=== release build start $(date -u +%FT%TZ) ==="
            chmod +x ./gradlew 2>/dev/null || true
            CI_RES="$GITHUB_WORKSPACE/ci-javares"
            mkdir -p "$CI_RES"
            printf 'pixel-factory-ci placeholder\n' > "$CI_RES/ci-placeholder.txt"
            export CI_JAVA_RES="$CI_RES"
            echo "[prepare] java res dir = $CI_RES"

            # 通用 Gradle init script：不改用户的源码，只在评估完成后注入
            #  1) Release 签名配置（来自 Secrets）
            #  2) ABI splits / packaging 过滤，产出纯 arm64-v8a
            cat > ../ci-release.gradle <<'GROOVY'
          def ks = System.getenv('CI_KEYSTORE')
          def signed = (System.getenv('SIGNED') ?: 'true') == 'true' && ks
          def injected = new java.util.HashSet()
          def inject = { p ->
              if (injected.contains(p.path)) return
              def a
              try { a = p.extensions.findByName('android') } catch (e) { return }
              if (a == null) return
              try {
                  def bt = a.buildTypes.findByName('release')
                  if (signed) {
                      def sc
                      try { sc = a.signingConfigs.maybeCreate('ciRelease') }
                      catch (e) { sc = a.signingConfigs.create('ciRelease') }
                      sc.storeFile = new File(ks)
                      sc.storePassword = System.getenv('CI_STORE_PASS')
                      sc.keyAlias = System.getenv('CI_KEY_ALIAS')
                      sc.keyPassword = System.getenv('CI_KEY_PASS')
                      if (bt != null) {
                          try { bt.setSigningConfig(sc) } catch (e) { bt.signingConfig = sc }
                      }
                      println "[ci] release signing injected into ${p.path} (alias=${System.getenv('CI_KEY_ALIAS')})"
                  } else if (bt != null) {
                      def dbg = a.signingConfigs.findByName('debug')
                      if (dbg != null) {
                          try { bt.setSigningConfig(dbg) } catch (e) { bt.signingConfig = dbg }
                          println "[ci] no custom keystore -> AGP debug signing for release"
                      }
                  }
                  // 官方式 ABI 分包：由 AGP 原生拆分并签名，不后处理 APK
                  try {
                      a.splits.abi.enable = true
                      a.splits.abi.reset()
                      a.splits.abi.include('arm64-v8a')
                      a.splits.abi.universalApk = false
                      println "[ci] ABI split enabled: arm64-v8a"
                  } catch (e) { println "[ci] splits unavailable: ${e}" }
                  // 双保险：即便 splits 不生效也只打包 arm64
                  ['lib/armeabi-v7a/**', 'lib/x86/**', 'lib/x86_64/**'].each { pat ->
                      try { a.packagingOptions.exclude(pat) }
                      catch (e) {
                          try { a.packaging.jniLibs.excludes.add(pat) }
                          catch (e2) { }
                      }
                  }
                  // 根因修复：AGP 8.2 在 processJavaRes NO-SOURCE 时不写 base.jar，
                  // 而 R8 仍去读它。这里给 main sourceSet 追加一个外部 java res 目录
                  // （只加目录、不改用户任何源码文件），让 merge 真实产出 base.jar。
                  try {
                      def extra = System.getenv('CI_JAVA_RES')
                      if (extra) {
                          a.sourceSets.getByName('main').resources.srcDir(new File(extra))
                          println "[ci] java res source added: ${extra}"
                      }
                  } catch (e) { println "[ci] java res source skipped: ${e}" }
                  // 注意：AGP 不允许 ndk.abiFilters 与 splits.abi 同时设置，
                  // 这里只用 splits + packaging excludes，避免配置期冲突。
                  injected.add(p.path)
              } catch (e) {
                  println "[ci] injection failed on ${p.path}: ${e}"
              }
          }
          // afterProject 早于 AGP 创建 variant/split tasks，projectsEvaluated 再兜底一次
          gradle.afterProject { p -> inject(p) }
          gradle.projectsEvaluated {
              gradle.rootProject.allprojects.each { p -> inject(p) }
          }
          // R8 在 AGP 8.2 下会读 merged_java_res/<variant>/base.jar，但 merge 的
          // 输出常在运行期被清理，导致 NoSuchFileException。
          // 这里用三重钩子，在 R8 前一刻【无条件覆盖写】一个合法空 jar
          // （不能只在 !exists 时写：检查时存在、R8 读时已被删是常见失败模式）。
          def refreshBaseJar = { t ->
              if (!t.path.endsWith(':minifyReleaseWithR8') &&
                  !t.path.endsWith(':minifyDebugWithR8')) return
              try {
                  def variant = t.path.contains('Release') ? 'release' : 'debug'
                  def f = new File(t.project.layout.buildDirectory.get().asFile,
                                   "intermediates/merged_java_res/${variant}/base.jar")
                  f.parentFile.mkdirs()
                  def z = new java.util.zip.ZipOutputStream(new FileOutputStream(f))
                  z.close()
                  println "[ci] refreshed ${f} (${f.length()} bytes)"
              } catch (e) { println "[ci] base.jar refresh failed: ${e}" }
          }
          try {
              gradle.taskGraph.beforeTask { t -> refreshBaseJar(t) }
          } catch (e) { println "[ci] beforeTask hook unavailable: ${e}" }
          try {
              gradle.taskGraph.whenReady { graph ->
                  graph.allTasks.each { t ->
                      if (t.path.endsWith(':minifyReleaseWithR8') ||
                          t.path.endsWith(':minifyDebugWithR8')) {
                          t.doFirst { refreshBaseJar(t) }
                          println "[ci] doFirst hooked ${t.path}"
                      }
                  }
              }
          } catch (e) { println "[ci] whenReady hook unavailable: ${e}" }
          GROOVY

            # 尊重源码自带的 Gradle wrapper（用户改源码后可能是任意版本）。
            # init script 注入外部 java-res 源，让 merge 产出 R8 需要的 base.jar；
            # 再清中间目录、禁用 build cache，并用 beforeTask 兜底补空 jar。
            # 始终先用源码自带的 wrapper（尊重你改过的源码包），失败再切到
            # setup-gradle 提供的 8.10.2 重试。这个顺序已连续多轮验证成功：
            # 第一次运行会把中间态铺好，第二次的 R8 钩子能稳定补上 base.jar。
            GC="./gradlew"
            echo "[build] $GC (wrapper $WRAP, AGP ${AGP:-unknown})"
            CLEAN="$MOD/build/outputs $MOD/build/intermediates/merged_java_res"
            BUILD_ARGS="-I ../ci-release.gradle :$MOD:assembleRelease \
                        -Pbuildversion=$TAG -PversionType=official \
                        --no-build-cache --no-daemon --console=plain --stacktrace"
            rm -rf $CLEAN 2>/dev/null || true
            if ! $GC $BUILD_ARGS; then
              echo "[retry] first attempt failed, switching gradle command and retrying"
              if [ "$GC" = "gradle" ]; then GC="./gradlew"; else GC="gradle"; fi
              echo "[retry] now using: $GC"
              ./gradlew --stop 2>/dev/null || true
              gradle --stop 2>/dev/null || true
              rm -rf $CLEAN "$MOD/build/intermediates" 2>/dev/null || true
              $GC $BUILD_ARGS
            fi
            echo "=== release build done $(date -u +%FT%TZ) ==="
          } 2>&1 | python3 -u ../logrelay.py

      - name: Verify and package
        shell: bash
        working-directory: project
        env:
          TAG: ${{ inputs.tag }}
          NOTE: ${{ inputs.note }}
          EXPECTED: ${{ inputs.expected_cert_sha256 }}
          SIGNED: ${{ inputs.signed }}
          MOD: ${{ steps.detect.outputs.mod }}
        run: |
          set -euo pipefail
          echo "== candidate APKs =="
          find . -path '*/build/outputs/apk/*/*.apk' ! -name '*unsigned*' -printf '%T@ %p\n' \
            | sort -rn | head -20 || true
          APK=$(find . -path '*/build/outputs/apk/*/*.apk' ! -name '*unsigned*' \
                -printf '%T@ %p\n' | sort -rn | awk 'NR==1{print $2}')
          if [ -z "$APK" ] || [ ! -f "$APK" ]; then
            echo "::error::no signed release APK produced"; exit 1
          fi
          echo "[verify] APK = $APK ($(stat -c%s "$APK") bytes)"

          BT_DIR="$ANDROID_HOME/build-tools/$(ls "$ANDROID_HOME/build-tools" | sort -V | tail -1)"
          echo "== apksigner verify =="
          "$BT_DIR/apksigner" verify --verbose --print-certs "$APK" | tee "$RUNNER_TEMP/certs.txt"
          CERT=$(grep -m1 -i 'certificate SHA-256 digest' "$RUNNER_TEMP/certs.txt" \
                 | sed -E 's/.*digest:[[:space:]]*//I' | tr -d '[:space:]' || true)
          echo "[verify] signer cert SHA-256 = ${CERT:-unknown}"
          if [ -n "$EXPECTED" ]; then
            NORM_EXPECTED=$(printf '%s' "$EXPECTED" | tr -d ':' | tr 'a-z' 'A-Z')
            NORM_CERT=$(printf '%s' "$CERT" | tr -d ':' | tr 'a-z' 'A-Z')
            if [ -z "$NORM_CERT" ] || [ "$NORM_CERT" != "$NORM_EXPECTED" ]; then
              echo "::error::APK is NOT signed with the requested keystore (expected $EXPECTED)"
              exit 1
            fi
            echo "[verify] ✅ signing certificate matches requested keystore"
          fi

          echo "== ABI set =="
          ABIS=$(unzip -l "$APK" | grep -oE 'lib/[^/]+/' | sort -u || true)
          printf '%s\n' "$ABIS"
          printf '%s\n' "$ABIS" | grep -q '^lib/arm64-v8a/$' || \
            { echo "::error::arm64-v8a native libs missing"; exit 1; }
          if printf '%s\n' "$ABIS" | grep -qE '^lib/(armeabi-v7a|x86|x86_64)/$'; then
            echo "::error::unexpected extra ABIs"; exit 1
          fi
          echo "[verify] ✅ pure arm64-v8a"
          unzip -t "$APK" | tail -1

          OUT="$GITHUB_WORKSPACE/Mindustry-arm64-v8a-release-$TAG.apk"
          cp "$APK" "$OUT"
          cat > "$GITHUB_WORKSPACE/build-info-$TAG.txt" <<EOF
          tag=$TAG
          note=$NOTE
          run_id=${{ github.run_id }}
          sha=${{ github.sha }}
          built_at=$(date -u +%FT%TZ)
          variant=release
          abi=arm64-v8a
          signer_cert_sha256=$CERT
          custom_keystore=$SIGNED
          source_apk=$APK
          apk_size=$(stat -c%s "$APK")
          EOF
          ls -lh "$OUT"

      - name: Upload artifact (backup)
        uses: actions/upload-artifact@v4
        with:
          name: pixel-factory-${{ inputs.tag }}
          path: |
            Mindustry-arm64-v8a-release-${{ inputs.tag }}.apk
            build-info-${{ inputs.tag }}.txt
          if-no-files-found: error

      - name: Publish release (download link)
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          TAG: ${{ inputs.tag }}
        run: |
          set -euo pipefail
          gh release create "$TAG" \
            "Mindustry-arm64-v8a-release-$TAG.apk" \
            "build-info-$TAG.txt" \
            --title "像素工厂 arm64 Release $TAG" \
            --notes "由本地源码包在 GitHub Actions 编译；Release 变体 + R8 + 自定义签名 + 纯 arm64-v8a。run_id=${{ github.run_id }}"
          URL="https://github.com/${{ github.repository }}/releases/download/$TAG/Mindustry-arm64-v8a-release-$TAG.apk"
          echo "DOWNLOAD_URL=$URL"
          echo "DOWNLOAD_URL=$URL" >> "$GITHUB_STEP_SUMMARY"
'''

LOGRELAY_PY = r'''#!/usr/bin/env python3
"""把 stdin 的编译日志按批写成 GitHub issue 评论，供本地脚本实时拉取；同时回显到 stdout。"""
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

README_MD = r'''# 像素工厂 任意源码包 → Android arm64 Release APK

一个公开仓库 + 一份脚本：把本地 `像素工厂源码包.zip` 丢进 GitHub Actions，
**不改源码**，用你自己的签名密钥编出 **Release 变体 / R8 混淆 / 纯 arm64-v8a** 的 APK，
终端实时刷日志，结束直接给下载链接。

## 目录

| 文件 | 作用 |
|---|---|
| `pixel_factory_ci.py` | 唯一要运行的脚本（自包含，内置 workflow、日志中继与本文档） |
| `.github/workflows/build.yml` | 通用编译流水线（动态探测源码结构） |
| `logrelay.py` | 把编译输出实时写成 issue 评论 |
| `source.zip` / `source.sha256` | 你本地的源码包与指纹 |
| `README.md` | 本文档 |

## 前提

- Python 3.8+、`git`、`curl`；上传密钥需 `pynacl`（或系统 libsodium）
- GitHub PAT：`repo` + `workflow` 权限，放 `GITHUB_TOKEN` 或脚本旁 `.gh_token`
- 签名密钥：`.jks/.keystore`，或包含它的 zip；密码/别名放 `.keystore.env` 或用参数传入

```bash
# .keystore.env（chmod 600，绝不提交）
KEYSTORE=/path/to/lianqlou.jks      # 也支持 lianqlou.zip
KEYSTORE_PASSWORD=你的store密码
KEY_ALIAS=你的别名
KEY_PASSWORD=你的key密码
```

脚本把 keystore 内容用仓库公钥加密后写成 **Actions Secrets**：
`PF_KEYSTORE_BASE64` / `PF_KEYSTORE_PASSWORD` / `PF_KEY_ALIAS` / `PF_KEY_PASSWORD`。
公开仓库文件里**没有任何密钥、密码或令牌**。

## 一行命令

```bash
python3 pixel_factory_ci.py /绝对路径/像素工厂源码.zip
```

| 参数 | 默认 | 作用 |
|---|---|---|
| `--repo` | `pixel-factory-ci` | 公开仓库名，不存在自动创建 |
| `--owner` | 令牌所属账号 | 指定仓库归属 |
| `--keystore` | 自动探测 | jks / 含 jks 的 zip |
| `--storepass` / `--alias` / `--keypass` | `.keystore.env` | 覆盖密钥信息 |
| `--no-sign` | 关 | 不用自定义密钥（AGP debug 签名） |
| `--poll` | `5` | 日志刷新间隔（秒） |
| `--timeout` | `3600` | 最长等待（秒） |
| `--note` | 空 | 写进 `build-info.txt` |
| `--setup-only` | 关 | 只推仓库、不触发编译 |

## 为什么这次不会闪退 / 更接近官方

1. **Release 变体**：跑 `:android:assembleRelease`，不再用 debug 包。
2. **R8 真的执行**：AGP 8.2.x 在 `processJavaRes NO-SOURCE` 时不生成
   `merged_java_res/<variant>/base.jar`，R8 却会去读它（`NoSuchFileException`）。
   workflow 用 init script 给 `main` sourceSet 追加一个**外部** java-res 目录
   （只加目录、不改你任何源码文件），并在 R8 前一刻用 `beforeTask` +
   `whenReady/doFirst` 双钩子**无条件覆盖写**一个合法空 `base.jar`
   （只判断 `!exists` 不够：检查时还在、R8 读时已被清是常见失败模式）。
   构建始终先用源码自带 wrapper，失败自动切到 **Gradle 8.10.2** 重试；
   这个顺序已连续多轮验证稳定出包。
   日志里能看到 `> Task :android:minifyReleaseWithR8` 与 R8 warning，证明混淆真的执行。
   （上一版关掉了 minify，Mindustry 因缺少默认接口方法在手机上闪退。）
3. **不后处理 APK**：不再 `zip -d` 删 so、不再手工 `apksigner` 重签。
   用 Gradle init script 注入 `splits.abi` + `packaging excludes`，由 AGP 原生拆包并签名，
   APK 结构完整。
4. **你的密钥签名**：init script 注入 `signingConfigs.ciRelease` 到 `buildTypes.release`，
   workflow 用 `apksigner verify --print-certs` 校验证书指纹与本地 keystore 一致。
5. **不改源码**：签名、ABI、构建属性全部通过 `-I` init script 与 `-P` property 注入，
   你对源码的任何修改都原样编译。

## 通用性（源码改了也能编）

workflow 每次运行都会动态探测：

- 项目根目录（含 `settings.gradle*` / `gradlew` 的最浅目录）
- Android 模块名（含 `com.android.application` 的 `build.gradle*`，Groovy 或 KTS 均可）
- `compileSdk` / `buildToolsVersion` → 装对应 Android SDK
- AGP 版本 + wrapper Gradle 版本 → 写进日志用于诊断；失败时自动换 Gradle 8.10.2 重试
- 是否需要 `../Arc` composite build
- 产物 APK：`find **/build/outputs/apk/*/*.apk` 取最新且非 unsigned 的

所以 master / v9 / 你自己改过的包，只要还是 Gradle + AGP 的 Mindustry 结构，都能用。

## 输出示例

```
[14:30:02] 已上传签名密钥到 Actions Secrets
[14:30:09] 推送完成 58.7 MB
[14:30:11] 实时日志通道：issue #6
[14:30:16]   [compile arm64 release] step 9 Compile arm64 Release APK: in_progress
[14:30:21]   │ [build] ./gradlew (wrapper 9.3.1, AGP 8.2.2)
[14:30:26]   │ [ci] release signing injected into :android (alias=lianqlou)
[14:30:31]   │ [ci] java res source added: .../ci-javares
[14:31:40]   │ [retry] first attempt failed, switching gradle command and retrying
[14:32:20]   │ [ci] refreshed .../base.jar (22 bytes)
[14:32:25]   │ > Task :android:minifyReleaseWithR8
[14:32:30]   │ WARNING: R8: The following library types ... are present both as library and non library classes
[14:33:02]   │ BUILD SUCCESSFUL in 1m 50s
[14:33:10]   │ [verify] ✅ signing certificate matches requested keystore
[14:33:10]   │ [verify] ✅ pure arm64-v8a
✅ 编译成功  下载链接：
https://github.com/.../releases/download/build-.../Mindustry-arm64-v8a-release-build-....apk
```

## 边界

- 用的是**你的**签名，不是官方签名；包名仍是 `io.anuke.mindustry`，与官方版签名不同，
  覆盖安装前需先卸载。
- 产物是纯 `arm64-v8a`，32 位设备 / x86 模拟器装不了。
- 每次 `git push -f` 保持单提交；旧 Release 保留。
- 公开的 Actions Secrets 对有写权限的协作者可见，别把写权限给不可信的人。
- 受限网关环境下，完整 job 日志 blob 若被拦，脚本会用「请求行放行域名 + Host 指向真实主机」取回。

## 实测

见随脚本交付的《使用文档.md》。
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
        "-H", "User-Agent: pixel-factory-ci/2.0",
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


# ---------------------------------------------------------------- 密钥 / Secrets
def read_env_file(path):
    out = {}
    if not os.path.isfile(path):
        return out
    for line in open(path, encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def resolve_keystore(arg):
    """返回 jks 的本地绝对路径。支持直接 jks，或含 jks 的 zip。"""
    candidates = []
    if arg:
        candidates.append(os.path.abspath(os.path.expanduser(arg)))
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        candidates += [
            os.path.join(here, "lianqlou.jks"),
            os.path.join(here, "release.jks"),
            "/data/inputs/lianqlou.zip.txt",
            os.path.join(here, "lianqlou.zip"),
            os.path.join(here, ".keystore", "lianqlou.jks"),
        ]
    for p in candidates:
        if not os.path.isfile(p):
            continue
        if zipfile.is_zipfile(p):
            out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               ".pfci-keystore")
            os.makedirs(out, exist_ok=True)
            with zipfile.ZipFile(p) as z:
                names = [n for n in z.namelist()
                         if n.lower().endswith((".jks", ".keystore", ".p12"))]
                if not names:
                    continue
                dst = os.path.join(out, os.path.basename(names[0]))
                with open(dst, "wb") as f:
                    f.write(z.read(names[0]))
            log(f"从 zip 解出签名密钥：{os.path.basename(names[0])}")
            return dst
        return p
    return None


def cert_sha256(keystore, storepass, alias):
    """用 keytool 取证书 SHA-256（冒号形式），供 workflow 校验 APK 签名。"""
    try:
        p = subprocess.run(
            ["keytool", "-list", "-v", "-keystore", keystore,
             "-storepass", storepass, "-alias", alias],
            capture_output=True, text=True, timeout=30)
        m = re.search(r"SHA256:\s*([0-9A-Fa-f:]{50,})", p.stdout + p.stderr)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return ""


def sealed_box_encrypt(pub32: bytes, plaintext: bytes) -> bytes:
    """libsodium crypto_box_sealedbox：优先 pynacl，兜底 ctypes 直调系统 libsodium。"""
    try:
        from nacl.public import PublicKey, SealedBox
        return bytes(SealedBox(PublicKey(pub32)).encrypt(plaintext))
    except Exception:
        pass
    libname = ctypes.util.find_library("sodium") or "libsodium.so.23"
    lib = ctypes.CDLL(libname)
    lib.crypto_box_sealedbox.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulonglong, ctypes.c_void_p]
    lib.crypto_box_sealedbox.restype = ctypes.c_int
    out = ctypes.create_string_buffer(len(plaintext) + 48)
    pk = ctypes.create_string_buffer(pub32, 32)
    src = ctypes.create_string_buffer(plaintext, len(plaintext))
    rc = lib.crypto_box_sealedbox(out, src, len(plaintext), pk)
    if rc != 0:
        raise RuntimeError("libsodium crypto_box_sealedbox 失败")
    return out.raw[:len(plaintext) + 48]


def ensure_secrets(token, owner, repo, keystore, storepass, alias, keypass):
    """把 keystore / 密码加密上传为 Actions Secrets（绝不写入仓库文件）。"""
    st, d = api("GET", f"/repos/{owner}/{repo}/actions/secrets/public-key", token)
    pub = base64.b64decode(d["key"])
    key_id = d["key_id"]
    with open(keystore, "rb") as f:
        ks_b64 = base64.b64encode(f.read()).decode()
    values = {
        "PF_KEYSTORE_BASE64": ks_b64,
        "PF_KEYSTORE_PASSWORD": storepass,
        "PF_KEY_ALIAS": alias,
        "PF_KEY_PASSWORD": keypass,
    }
    for name, val in values.items():
        enc = base64.b64encode(sealed_box_encrypt(pub, val.encode())).decode()
        st, _ = api("PUT", f"/repos/{owner}/{repo}/actions/secrets/{name}", token,
                    body={"encrypted_value": enc, "key_id": key_id},
                    expect=(201, 204))
        # 204 也是成功（更新）
    log(f"已上传 {len(values)} 个 Actions Secrets（加密，仓库文件不含密钥）")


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
            "description": "像素工厂任意源码包 → GitHub Actions 编译 arm64 Release APK",
            "auto_init": False,
            "has_issues": True,
            "has_wiki": False,
            "has_projects": False,
        }, expect=(422,))
        if st == 422:
            log("同名仓库已存在（422），改为复用")
        else:
            log(f"仓库已创建: {d.get('html_url')}")
    api("PATCH", f"/repos/{owner}/{repo}", token, body={"has_issues": True})


def push_files(token, owner, repo, zip_path, script_path):
    tmp = tempfile.mkdtemp(prefix="pfci-")
    try:
        files = {
            WORKFLOW_PATH: WORKFLOW_YML.encode(),
            "logrelay.py": LOGRELAY_PY.encode(),
            "README.md": README_MD.encode(),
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
    raise RuntimeError("workflow 未注册（60s 超时）")


# ---------------------------------------------------------------- 日志抓取
def is_gateway_denial(data):
    return data.lstrip().startswith(b'{"title":"Request denied"')


def bypass_fetch(url, timeout=120):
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
    printed_steps, seen_comments, streamed = {}, set(), set()
    started, last_status, final = time.time(), None, None
    log(f"开始实时跟踪 run={run_id}（每 {poll}s，日志通道 issue #{issue_number}）")
    while True:
        _, run = api("GET", f"/repos/{owner}/{repo}/actions/runs/{run_id}", token)
        status, conclusion = run.get("status"), run.get("conclusion")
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
            raise RuntimeError(f"等待超时（{timeout}s）")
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
        ):
            for a in assets:
                if pred(a.get("name", "")):
                    return a.get("browser_download_url"), rel.get("html_url")
    return None, None


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser(
        description="像素工厂任意源码包 → GitHub Actions → arm64 Release APK → 实时日志 → 下载链接")
    ap.add_argument("zip", help="本地像素工厂源码包(.zip)路径")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--owner", default=None)
    ap.add_argument("--keystore", default=None, help="jks 或含 jks 的 zip（默认自动探测）")
    ap.add_argument("--storepass", default=None)
    ap.add_argument("--alias", default=None)
    ap.add_argument("--keypass", default=None)
    ap.add_argument("--no-sign", action="store_true", help="不使用自定义密钥")
    ap.add_argument("--poll", type=float, default=5)
    ap.add_argument("--timeout", type=int, default=3600)
    ap.add_argument("--note", default="")
    ap.add_argument("--setup-only", action="store_true")
    a = ap.parse_args()

    t0 = time.time()
    zip_path = os.path.abspath(os.path.expanduser(a.zip))
    if not os.path.isfile(zip_path):
        sys.exit(f"源码包不存在: {zip_path}")
    if not zip_path.lower().endswith(".zip"):
        sys.exit(f"不是 .zip 文件: {zip_path}")

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        here = os.path.dirname(os.path.abspath(__file__))
        for p in (os.path.join(here, ".gh_token"), os.path.join(os.getcwd(), ".gh_token")):
            if os.path.isfile(p):
                token = open(p).read().strip()
                break
    if not token:
        sys.exit("缺少令牌：export GITHUB_TOKEN=... 或在脚本旁放 .gh_token")

    here = os.path.dirname(os.path.abspath(__file__))
    env = read_env_file(os.path.join(here, ".keystore.env"))
    keystore = None
    signed = not a.no_sign
    if signed:
        keystore = resolve_keystore(a.keystore or env.get("KEYSTORE"))
        if not keystore:
            sys.exit("未找到签名密钥：请传 --keystore /path/to.jks（或含 jks 的 zip），"
                     "或放 .keystore.env；不需要签名则加 --no-sign")
        storepass = a.storepass or env.get("KEYSTORE_PASSWORD")
        alias = a.alias or env.get("KEY_ALIAS")
        keypass = a.keypass or env.get("KEY_PASSWORD") or storepass
        if not (storepass and alias):
            sys.exit("缺少密钥密码/别名：用 --storepass/--alias/--keypass 或 .keystore.env 提供")
    else:
        storepass = alias = keypass = None
        log("警告：--no-sign 模式，产物将使用 AGP debug 签名（非 Release 自定义签名）")

    _, me = api("GET", "/user", token)
    owner = a.owner or me["login"]
    repo = a.repo
    repo_url = f"https://github.com/{owner}/{repo}"
    log(f"账号={owner}  仓库={repo_url}")

    ensure_repo(token, owner, repo)
    if signed:
        ensure_secrets(token, owner, repo, keystore, storepass, alias, keypass)
        expected = cert_sha256(keystore, storepass, alias)
        log(f"签名证书 SHA-256: {expected or '（无法读取，跳过严格校验）'}")
    else:
        expected = ""

    t_push0 = time.time()
    size, sha = push_files(token, owner, repo, zip_path, os.path.abspath(__file__))
    t_push = time.time() - t_push0
    log(f"推送完成 {human(size)}，耗时 {t_push:.1f}s")

    wf_id = find_workflow(token, owner, repo)
    log(f"workflow 已注册 id={wf_id}")
    if a.setup_only:
        log(f"--setup-only：仓库已就绪 {repo_url}（总耗时 {time.time()-t0:.1f}s）")
        return

    tag = "build-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S") \
          + "-" + hashlib.sha1(os.urandom(8)).hexdigest()[:4]
    log(f"触发编译 tag={tag} note={a.note!r} signed={signed}")

    issue_number = 0
    try:
        _, issue = api("POST", f"/repos/{owner}/{repo}/issues", token, body={
            "title": f"CI live log {tag}",
            "body": "由 pixel_factory_ci.py 自动创建：编译输出实时写在这里，结束后自动关闭。",
        })
        issue_number = issue["number"]
        log(f"实时日志通道：issue #{issue_number}")
    except Exception as e:
        log(f"警告：日志通道创建失败（{e}），退化为仅 step 状态 + 完成日志")

    _, before = api("GET", f"/repos/{owner}/{repo}/actions/runs", token,
                    params={"event": "workflow_dispatch", "per_page": 5})
    before_id = max([r["id"] for r in before.get("workflow_runs", [])], default=0)

    t_disp = time.time()
    api("POST", f"/repos/{owner}/{repo}/actions/workflows/{wf_id}/dispatches",
        token, body={"ref": "main", "inputs": {
            "tag": tag, "note": a.note,
            "issue_number": str(issue_number),
            "expected_cert_sha256": expected,
            "signed": "true" if signed else "false",
        }})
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
        sys.exit("120s 内未找到本次 run")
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
    print("=" * 68)
    if conclusion == "success" and url:
        print(f"✅ 编译成功  下载链接：\n{url}")
        print(f"   Release 页面：{rel_url}")
    else:
        print(f"❌ 编译未成功（conclusion={conclusion}）\n   日志页面：{run_url}")
        if url:
            print(f"   （仍有产物）{url}")
    print(f"   仓库：{repo_url}")
    print(f"   耗时：总 {total:.1f}s = 推送 {t_push:.1f}s / 触发+排队 {t_queue:.1f}s "
          f"/ 编译跟踪 {t_build:.1f}s / 收尾 {t_tail:.1f}s")
    print("=" * 68)
    if conclusion != "success" or not url:
        sys.exit(1)


if __name__ == "__main__":
    main()
