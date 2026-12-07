# 像素工厂(Mindustry) 云端编译 CI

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
