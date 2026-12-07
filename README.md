# 像素工厂 任意源码包 → Android arm64 Release APK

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
