# 快传 —— 手机、电脑之间直接传文件

不用微信、不用网盘、不用登录。原图原视频，不压缩。
安卓、iPhone、Windows 电脑之间随便传，几个 GB 的大文件也行。

---

## 👵 第一步：下载（只点一个）

| 你想怎么传 | 点这里下载 |
|---|---|
| **手机 ⇄ 电脑** | 👉 **[下载电脑版 快传.exe](https://github.com/Lanskttee/QuickTransfer/raw/main/download/QuickTransfer.exe)** |
| **安卓手机 ⇄ iPhone / 另一台手机**（不用电脑） | 👉 **[下载安卓版 快传.apk](https://github.com/Lanskttee/QuickTransfer/raw/main/download/QuickTransfer.apk)**（在安卓手机上点） |

> iPhone 什么都不用装。

---

## 🖥️ 电脑版怎么用

1. 双击下载好的 **QuickTransfer.exe**。
   - 如果出现蓝色框「Windows 已保护你的电脑」：点 **更多信息** → **仍要运行**。
   - 如果问「是否允许访问网络」：点 **允许**。
2. 电脑上会自动打开一个网页，上面有个**二维码**。
3. 手机连上**和电脑同一个 Wi-Fi**，用**相机**对着二维码扫一下，点弹出的链接。
4. 手机上点 **「选择文件」** 就发到电脑了；电脑上发的文件，手机上点 **「下载」**。

用完关掉黑色窗口就行。

## 📱 安卓版怎么用（两台手机之间，不要电脑）

1. 在安卓手机上点上面的链接下载 **QuickTransfer.apk**，点开安装。
   - 如果提示「禁止安装未知来源应用」：点 **设置** → 打开 **允许**，再返回安装。
2. 打开「**快传**」，问能不能发通知：点 **允许**。屏幕上会出现**二维码**。
3. 两台手机连**同一个 Wi-Fi**。
   没有 Wi-Fi？在安卓手机上打开 **个人热点**，让 iPhone 连这个热点（两台手机之间传，不花流量）。
4. iPhone 打开**相机**扫二维码，点弹出的链接：
   - **iPhone → 安卓**：在 iPhone 上点「选择文件」。安卓收到后在「下载/快传」文件夹，相册里也能看到照片视频。
   - **安卓 → iPhone**：在安卓的快传里点「选择文件」，然后在 iPhone 上点「下载」。
   - 文字、链接、验证码：两边都能发，对方点「复制」。

---

## ❓ 常见问题

- **扫码后打不开？** 两台设备必须连同一个 Wi-Fi（或热点）。手机上开着 VPN/加速器的话先关掉。
- **大文件传到一半断了？** 不用管，会自动接着传。传的时候别锁屏、别关网页。
- **iPhone 照片变成 JPG 了？** 从「照片」里选时 iPhone 会自动转换。要原图：先存到「文件」App，再从「选取文件」里选。
- **安全吗？** 文件只在你家 Wi-Fi 里直接传，不经过任何服务器；二维码里带有一次性密码，别人扫不到你的页面。

---

<details>
<summary>给会写代码的人：项目结构和自己编译</summary>

- `quicktransfer.py` —— 电脑版，只用 Python 标准库。也可以直接 `python quicktransfer.py` 运行（`--dir 路径` 指定保存位置，`--no-browser` 不自动开浏览器）。网页界面（`PAGE_HTML`）也在这个文件里，安卓版构建时会直接取用，两边是同一份页面。
- `android/` —— 安卓版：纯 Java 写的 HTTP 服务 + WebView 界面，不依赖任何第三方库，不用 Gradle。
- `build/build_exe.py` —— 用 PyInstaller 打包 exe（见文件开头的说明）。
- `android/build_apk.py` —— 需要 JDK 17 和 Android SDK（`platforms;android-34`、`build-tools;34.0.0`），默认在 `E:\AndroidBuild`，可用环境变量 `QT_ANDROID_TOOLS` 改。第一次构建会生成签名密钥 `android/quicktransfer.keystore`（不在仓库里，请自己备份；以后升级必须用同一个密钥）。

传输协议：分块（32 MB）断点续传上传 `POST /api/upload`，支持 Range 的下载 `GET /d/<文件名>`，访问需要二维码里的令牌。
</details>
