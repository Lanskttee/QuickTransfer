package com.quicktransfer.app;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;

/** 在电脑上运行安卓版的服务核心，用来做自动化测试（不打进 APK） */
public final class DesktopMain {
    public static void main(String[] a) throws Exception {
        if (a.length > 0 && a[0].equals("qr")) {           // 打印二维码矩阵，供 OpenCV 解码校验
            boolean[][] m = Qr.matrix(a[1]);
            StringBuilder sb = new StringBuilder();
            for (boolean[] row : m) { for (boolean v : row) sb.append(v ? '1' : '0'); sb.append('\n'); }
            System.out.print(sb);
            return;
        }
        final File share = new File(a[0]), data = new File(a[1]), page = new File(a[2]);
        share.mkdirs();
        HttpServer s = new HttpServer(new HttpServer.Host() {
            public File shareDir() { return share; }
            public String shareLabel() { return share.getAbsolutePath(); }
            public File dataDir() { return data; }
            public byte[] asset(String n) throws IOException { return Files.readAllBytes(page.toPath()); }
            public String mime(String n) { String m = java.net.URLConnection.guessContentTypeFromName(n); return m == null ? "application/octet-stream" : m; }
            public void onFileChanged(File f) { }
            public void log(String m) { System.out.println(m); }
        });
        s.start();
        System.out.println("READY " + s.port() + " " + s.token());
        Thread.currentThread().join();
    }
}
