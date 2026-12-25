"""
快传 安卓版 构建脚本（不用 Gradle，直接调用 Android SDK 工具）
用法：  python build_apk.py            -> 生成 ..\发布\快传.apk
        python build_apk.py desktop    -> 只编译服务核心到 out\desktop，供电脑上测试
网页直接取自 ..\quicktransfer.py 里的 PAGE_HTML，保证电脑版和安卓版是同一份页面。
"""
import ast, glob, os, shutil, subprocess, sys, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOOLS = os.environ.get("QT_ANDROID_TOOLS", r"E:\AndroidBuild")
JDK = os.path.join(TOOLS, "jdk17")
SDK = os.path.join(TOOLS, "sdk")
BT = os.path.join(SDK, "build-tools", "34.0.0")
ANDROID_JAR = os.path.join(SDK, "platforms", "android-34", "android.jar")
OUT = os.path.join(HERE, "out")
KEYSTORE = os.path.join(HERE, "quicktransfer.keystore")   # 以后升级必须用同一个签名，请勿删除
STOREPASS = "quicktransfer"
VERSION_CODE, VERSION_NAME = "2", "1.1"

env = dict(os.environ, JAVA_HOME=JDK, PATH=os.path.join(JDK, "bin") + os.pathsep + os.environ.get("PATH", ""))


def run(*cmd):
    print(">", " ".join(os.path.basename(c) if i == 0 else c for i, c in enumerate(cmd))[:160])
    subprocess.run(list(cmd), check=True, env=env)


def page_html():
    src = open(os.path.join(ROOT, "quicktransfer.py"), encoding="utf-8").read()
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "PAGE_HTML" for t in node.targets):
            return ast.literal_eval(node.value)
    raise SystemExit("PAGE_HTML not found")


def javac(dest, sources, android=True):
    os.makedirs(dest, exist_ok=True)
    cmd = [os.path.join(JDK, "bin", "javac.exe"), "-encoding", "UTF-8", "-nowarn", "-Xlint:-options", "-d", dest]
    if android:
        # --release 8 提供 Java 标准库（含 lambda 所需的 LambdaMetafactory），android.jar 提供安卓 API；d8 负责脱糖
        cmd += ["--release", "8", "-classpath", ANDROID_JAR]
    run(*cmd, *sources)


def build_desktop():
    shutil.rmtree(os.path.join(OUT, "desktop"), ignore_errors=True)
    core = [os.path.join(HERE, "src", "com", "quicktransfer", "app", n) for n in ("Json.java", "Qr.java", "HttpServer.java")]
    javac(os.path.join(OUT, "desktop"), core + [os.path.join(HERE, "test", "DesktopMain.java")], android=False)
    with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as f:
        f.write(page_html())
    print("desktop build ok")


def build_apk():
    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(os.path.join(OUT, "assets"))
    with open(os.path.join(OUT, "assets", "index.html"), "w", encoding="utf-8") as f:
        f.write(page_html())

    aapt2 = os.path.join(BT, "aapt2.exe")
    run(aapt2, "compile", "--dir", os.path.join(HERE, "res"), "-o", os.path.join(OUT, "res.zip"))
    run(aapt2, "link", "-o", os.path.join(OUT, "base.apk"), "-I", ANDROID_JAR,
        "--manifest", os.path.join(HERE, "AndroidManifest.xml"), "-A", os.path.join(OUT, "assets"),
        "--min-sdk-version", "21", "--target-sdk-version", "34",
        "--version-code", VERSION_CODE, "--version-name", VERSION_NAME, os.path.join(OUT, "res.zip"))

    sources = glob.glob(os.path.join(HERE, "src", "**", "*.java"), recursive=True)
    javac(os.path.join(OUT, "classes"), sources)
    classes = glob.glob(os.path.join(OUT, "classes", "**", "*.class"), recursive=True)
    os.makedirs(os.path.join(OUT, "dex"))
    run(os.path.join(BT, "d8.bat"), "--release", "--min-api", "21", "--lib", ANDROID_JAR,
        "--output", os.path.join(OUT, "dex"), *classes)

    unsigned = os.path.join(OUT, "unsigned.apk")
    shutil.copy(os.path.join(OUT, "base.apk"), unsigned)
    with zipfile.ZipFile(unsigned, "a", zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(OUT, "dex", "classes.dex"), "classes.dex")
    aligned = os.path.join(OUT, "aligned.apk")
    run(os.path.join(BT, "zipalign.exe"), "-p", "-f", "4", unsigned, aligned)

    if not os.path.exists(KEYSTORE):
        run(os.path.join(JDK, "bin", "keytool.exe"), "-genkeypair", "-keystore", KEYSTORE, "-alias", "quicktransfer",
            "-keyalg", "RSA", "-keysize", "2048", "-validity", "36500", "-storepass", STOREPASS,
            "-keypass", STOREPASS, "-dname", "CN=QuickTransfer")
    os.makedirs(os.path.join(ROOT, "发布"), exist_ok=True)
    final = os.path.join(ROOT, "发布", "快传.apk")
    run(os.path.join(BT, "apksigner.bat"), "sign", "--ks", KEYSTORE, "--ks-pass", "pass:" + STOREPASS,
        "--v4-signing-enabled", "false", "--out", final, aligned)
    run(os.path.join(BT, "apksigner.bat"), "verify", "--print-certs", final)
    print("APK ->", final, os.path.getsize(final), "bytes")


if __name__ == "__main__":
    build_desktop() if sys.argv[1:] == ["desktop"] else build_apk()
