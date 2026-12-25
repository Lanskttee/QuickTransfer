package com.quicktransfer.app;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.ByteArrayOutputStream;
import java.io.EOFException;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.RandomAccessFile;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Calendar;
import java.util.Collections;
import java.util.HashMap;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.zip.CRC32;

/**
 * 快传的 HTTP 服务（纯 Java，不依赖 Android API）。
 * 接口与电脑版 quicktransfer.py 完全一致，所以网页是同一份。
 */
public final class HttpServer {

    /** 平台相关的部分由外部提供（安卓 / 电脑测试） */
    public interface Host {
        File shareDir();
        String shareLabel();
        File dataDir();
        byte[] asset(String name) throws IOException;
        String mime(String name);
        void onFileChanged(File f);
        void log(String msg);
    }

    static final int CHUNK = 1 << 20;
    static final long RESERVE = 200L << 20;
    static final int START_PORT = 8765;

    private final Host host;
    private final Object lock = new Object();
    private final SecureRandom rnd = new SecureRandom();
    private String token;
    private final List<Map<String, Object>> texts = new ArrayList<>();
    private final Map<String, Object> meta = new LinkedHashMap<>();
    private final Map<String, Object> crcs = new LinkedHashMap<>();   // 路径 -> [大小, 修改时间, crc32]，打包下载用
    private final Map<String, Upload> uploads = new HashMap<>();
    private final LinkedHashMap<String, String> finished = new LinkedHashMap<String, String>() {
        @Override protected boolean removeEldestEntry(Map.Entry<String, String> e) { return size() > 500; }
    };

    private ServerSocket ss;
    private ExecutorService pool;
    private volatile boolean running;
    private volatile int port;
    private byte[] page;

    private static final class Upload {
        File dir, tmp;
        String name;
        long total;
        boolean busy, cancelled;
    }

    public HttpServer(Host host) {
        this.host = host;
    }

    public int port() { return port; }

    public String token() { return token; }

    // ------------------------------------------------------------------ 启动 / 停止
    @SuppressWarnings("unchecked")
    public synchronized void start() throws IOException {
        if (running) return;
        File data = host.dataDir();
        data.mkdirs();
        File tf = new File(data, "token.txt");
        if (tf.exists()) token = readText(tf).trim();
        if (token == null || token.isEmpty()) {
            token = randomToken(8);
            writeBytes(tf, token.getBytes(StandardCharsets.UTF_8));
        }
        try {
            Object t = Json.parse(readText(new File(data, "texts.json")));
            if (t instanceof List) for (Object o : (List<Object>) t) if (o instanceof Map) texts.add((Map<String, Object>) o);
        } catch (Exception ignored) { }
        try { meta.putAll(Json.obj(readText(new File(data, "meta.json")))); } catch (Exception ignored) { }
        try { crcs.putAll(Json.obj(readText(new File(data, "crc.json")))); } catch (Exception ignored) { }
        page = host.asset("index.html");
        cleanParts();

        IOException last = null;
        for (int p = START_PORT; p < START_PORT + 20; p++) {
            try {
                ServerSocket s = new ServerSocket();
                s.setReuseAddress(true);
                s.bind(new InetSocketAddress(p));
                ss = s;
                port = p;
                break;
            } catch (IOException e) { last = e; }
        }
        if (ss == null) throw last != null ? last : new IOException("no port");
        running = true;
        pool = Executors.newCachedThreadPool();
        Thread t = new Thread(this::acceptLoop, "qt-accept");
        t.setDaemon(true);
        t.start();
        host.log("快传已启动，端口 " + port);
    }

    public synchronized void stop() {
        running = false;
        try { if (ss != null) ss.close(); } catch (IOException ignored) { }
        if (pool != null) pool.shutdownNow();
        ss = null;
    }

    private void acceptLoop() {
        while (running) {
            try {
                final Socket s = ss.accept();
                s.setSoTimeout(60_000);
                s.setTcpNoDelay(true);
                try { s.setReceiveBufferSize(1 << 20); } catch (Exception ignored) { }
                pool.execute(() -> serve(s));
            } catch (IOException e) {
                if (!running) return;
            } catch (Exception e) {
                if (!running) return;
            }
        }
    }

    private void cleanParts() {
        File[] fs = host.shareDir().listFiles();
        if (fs == null) return;
        synchronized (lock) {
            for (File f : fs) {
                if (!f.isFile() || !f.getName().startsWith(".") || !f.getName().endsWith(".part")) continue;
                boolean inUse = false;
                for (Upload u : uploads.values()) if (u.tmp.equals(f)) inUse = true;
                if (!inUse) f.delete();
            }
        }
    }

    // ------------------------------------------------------------------ 网络地址
    /** 本机可被其他设备访问的 IPv4 地址，热点/Wi-Fi 优先，排除移动数据和 VPN */
    public static List<String> lanIps() {
        List<String[]> found = new ArrayList<>();
        try {
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback()) continue;
                String n = ni.getName().toLowerCase(Locale.ROOT);
                if (n.startsWith("rmnet") || n.startsWith("ccmni") || n.startsWith("tun") || n.startsWith("ppp")
                        || n.startsWith("dummy") || n.startsWith("v4-") || n.startsWith("clat")) continue;
                for (InetAddress a : Collections.list(ni.getInetAddresses())) {
                    if (!(a instanceof Inet4Address) || a.isLoopbackAddress() || a.isLinkLocalAddress()) continue;
                    int rank = n.startsWith("ap") || n.startsWith("swlan") || n.startsWith("softap") ? 0
                             : n.startsWith("wlan") ? 1 : n.startsWith("eth") || n.startsWith("en") ? 2 : 3;
                    found.add(new String[]{String.valueOf(rank), a.getHostAddress()});
                }
            }
        } catch (Exception ignored) { }
        Collections.sort(found, (x, y) -> x[0].compareTo(y[0]));
        List<String> out = new ArrayList<>();
        for (String[] f : found) if (!out.contains(f[1])) out.add(f[1]);
        if (out.isEmpty()) out.add("127.0.0.1");
        return out;
    }

    public String accessUrl(String ip) {
        return "http://" + ip + ":" + port + "/?k=" + token;
    }

    // ------------------------------------------------------------------ HTTP 解析
    private static final class Req {
        String method, path, query;
        Map<String, String> headers = new HashMap<>();
        Map<String, String> q = new HashMap<>();
        long length;
        boolean local;
        InputStream in;
        OutputStream out;
        boolean close;

        String h(String k) { String v = headers.get(k); return v == null ? "" : v; }

        String q(String k, String d) { String v = q.get(k); return v == null ? d : v; }
    }

    private void serve(Socket s) {
        try {
            InputStream in = new BufferedInputStream(s.getInputStream(), 64 * 1024);
            OutputStream out = new BufferedOutputStream(s.getOutputStream(), 64 * 1024);
            while (running) {
                Req r = readRequest(in);
                if (r == null) break;
                r.in = in;
                r.out = out;
                r.local = s.getInetAddress().isLoopbackAddress();
                if ("close".equalsIgnoreCase(r.h("connection"))) r.close = true;
                try {
                    route(r);
                } catch (IOException e) {
                    throw e;
                } catch (Exception e) {
                    r.close = true;
                    send(r, 500, "text/plain; charset=utf-8", ("error: " + e).getBytes(StandardCharsets.UTF_8), null);
                }
                out.flush();
                if (r.close) break;
            }
        } catch (IOException ignored) {
        } finally {
            try { s.close(); } catch (IOException ignored) { }
        }
    }

    private static String readLine(InputStream in, int[] budget) throws IOException {
        ByteArrayOutputStream b = new ByteArrayOutputStream(128);
        while (true) {
            int c = in.read();
            if (c < 0) { if (b.size() == 0) return null; break; }
            if (--budget[0] < 0) throw new IOException("header too large");
            if (c == '\n') break;
            if (c != '\r') b.write(c);
        }
        return new String(b.toByteArray(), StandardCharsets.ISO_8859_1);
    }

    private static Req readRequest(InputStream in) throws IOException {
        int[] budget = {32 * 1024};
        String line;
        do {
            line = readLine(in, budget);
            if (line == null) return null;
        } while (line.isEmpty());
        String[] parts = line.split(" ");
        if (parts.length < 2) throw new IOException("bad request line");
        Req r = new Req();
        r.method = parts[0].toUpperCase(Locale.ROOT);
        String target = parts[1];
        int qi = target.indexOf('?');
        r.path = qi >= 0 ? target.substring(0, qi) : target;
        r.query = qi >= 0 ? target.substring(qi + 1) : "";
        while (true) {
            String h = readLine(in, budget);
            if (h == null || h.isEmpty()) break;
            int c = h.indexOf(':');
            if (c > 0) r.headers.put(h.substring(0, c).trim().toLowerCase(Locale.ROOT), h.substring(c + 1).trim());
        }
        String cl = r.headers.get("content-length");
        try { r.length = cl == null ? 0 : Long.parseLong(cl.trim()); } catch (NumberFormatException e) { r.length = -1; }
        for (String kv : r.query.split("&")) {
            if (kv.isEmpty()) continue;
            int e = kv.indexOf('=');
            String k = pct(e >= 0 ? kv.substring(0, e) : kv, true);
            String v = e >= 0 ? pct(kv.substring(e + 1), true) : "";
            if (!r.q.containsKey(k)) r.q.put(k, v);
        }
        return r;
    }

    /** 百分号解码（UTF-8） */
    static String pct(String s, boolean plusIsSpace) {
        ByteArrayOutputStream b = new ByteArrayOutputStream(s.length());
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '%' && i + 2 < s.length()) {
                try {
                    b.write(Integer.parseInt(s.substring(i + 1, i + 3), 16));
                    i += 2;
                    continue;
                } catch (NumberFormatException ignored) { }
            }
            if (c == '+' && plusIsSpace) { b.write(' '); continue; }
            byte[] cb = String.valueOf(c).getBytes(StandardCharsets.UTF_8);
            b.write(cb, 0, cb.length);
        }
        return new String(b.toByteArray(), StandardCharsets.UTF_8);
    }

    static String urlEncode(String s) {
        StringBuilder sb = new StringBuilder();
        for (byte b : s.getBytes(StandardCharsets.UTF_8)) {
            int c = b & 0xFF;
            if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || "-_.~".indexOf(c) >= 0)
                sb.append((char) c);
            else sb.append('%').append(String.format("%02X", c));
        }
        return sb.toString();
    }

    // ------------------------------------------------------------------ 响应
    private static String reason(int code) {
        switch (code) {
            case 200: return "OK";
            case 204: return "No Content";
            case 206: return "Partial Content";
            case 302: return "Found";
            case 400: return "Bad Request";
            case 403: return "Forbidden";
            case 404: return "Not Found";
            case 409: return "Conflict";
            case 410: return "Gone";
            case 411: return "Length Required";
            case 416: return "Range Not Satisfiable";
            case 507: return "Insufficient Storage";
            default: return "Error";
        }
    }

    private static void head(Req r, int code, String ctype, long len, Map<String, String> extra) throws IOException {
        StringBuilder sb = new StringBuilder();
        sb.append("HTTP/1.1 ").append(code).append(' ').append(reason(code)).append("\r\n");
        sb.append("Server: QuickTransfer-Android/1.2\r\n");
        sb.append("Content-Type: ").append(ctype).append("\r\n");
        sb.append("Content-Length: ").append(len).append("\r\n");
        if (extra == null || !extra.containsKey("Cache-Control")) sb.append("Cache-Control: no-store\r\n");
        if (extra != null) for (Map.Entry<String, String> e : extra.entrySet())
            sb.append(e.getKey()).append(": ").append(e.getValue()).append("\r\n");
        if (r.close) sb.append("Connection: close\r\n");
        sb.append("\r\n");
        r.out.write(sb.toString().getBytes(StandardCharsets.UTF_8));
    }

    private static void send(Req r, int code, String ctype, byte[] body, Map<String, String> extra) throws IOException {
        head(r, code, ctype, body.length, extra);
        if (!"HEAD".equals(r.method)) r.out.write(body);
    }

    private static void text(Req r, int code, String msg) throws IOException {
        send(r, code, "text/plain; charset=utf-8", msg.getBytes(StandardCharsets.UTF_8), null);
    }

    private static void json(Req r, int code, Object o) throws IOException {
        send(r, code, "application/json; charset=utf-8", Json.enc(o).getBytes(StandardCharsets.UTF_8), null);
    }

    /** 请求体没读完就拒绝：必须关闭连接 */
    private static void reject(Req r, int code, String msg) throws IOException {
        r.close = true;
        text(r, code, msg);
    }

    private static String readBody(Req r, int limit) throws IOException {
        if (r.length < 0 || r.length > limit) throw new IllegalArgumentException("body too large");
        byte[] b = new byte[(int) r.length];
        int f = 0;
        while (f < b.length) {
            int n = r.in.read(b, f, b.length - f);
            if (n < 0) throw new EOFException();
            f += n;
        }
        r.length = 0;
        return new String(b, StandardCharsets.UTF_8);
    }

    private static void drain(Req r) throws IOException {
        byte[] buf = new byte[64 * 1024];
        long rem = r.length;
        while (rem > 0) {
            int n = r.in.read(buf, 0, (int) Math.min(buf.length, rem));
            if (n < 0) throw new EOFException();
            rem -= n;
        }
        r.length = 0;
    }

    // ------------------------------------------------------------------ 路由
    private boolean authed(Req r) {
        if (r.local) return true;
        for (String c : r.h("cookie").split(";")) {
            c = c.trim();
            if (c.startsWith("qt_k=") && constantEq(c.substring(5), token)) return true;
        }
        return false;
    }

    private static boolean constantEq(String a, String b) {
        byte[] x = a.getBytes(StandardCharsets.UTF_8), y = b.getBytes(StandardCharsets.UTF_8);
        return java.security.MessageDigest.isEqual(x, y);
    }

    private static final String DENIED = "<!doctype html><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            + "<title>快传</title><body style=\"font-family:system-ui;padding:40px 24px;text-align:center;color:#333\">"
            + "<h2>需要扫码进入</h2><p>请扫描运行快传的设备上显示的二维码。</p></body>";

    private void route(Req r) throws IOException {
        boolean get = "GET".equals(r.method) || "HEAD".equals(r.method);
        boolean post = "POST".equals(r.method);
        String p = r.path;

        if (get && p.equals("/")) {
            if (token.equals(r.q("k", ""))) {
                Map<String, String> h = new LinkedHashMap<>();
                h.put("Location", "/");
                h.put("Set-Cookie", "qt_k=" + token + "; Max-Age=315360000; Path=/; SameSite=Lax; HttpOnly");
                send(r, 302, "text/plain", new byte[0], h);
                return;
            }
            if (!authed(r)) { send(r, 403, "text/html; charset=utf-8", DENIED.getBytes(StandardCharsets.UTF_8), null); return; }
            send(r, 200, "text/html; charset=utf-8", page, null);
            return;
        }
        if (get && p.equals("/favicon.ico")) { send(r, 204, "text/plain", new byte[0], null); return; }
        if (!authed(r)) {
            if (post && r.length != 0) reject(r, 403, "forbidden"); else text(r, 403, "forbidden");
            return;
        }

        if (get) {
            switch (p) {
                case "/api/state": {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("files", listFiles());
                    List<Map<String, Object>> t;
                    synchronized (lock) { t = new ArrayList<>(texts); }
                    Collections.reverse(t);
                    m.put("texts", t);
                    json(r, 200, m);
                    return;
                }
                case "/api/upload/status": {
                    String id = r.q("id", "");
                    synchronized (lock) {
                        if (finished.containsKey(id)) {
                            send(r, 200, "application/json; charset=utf-8", finished.get(id).getBytes(StandardCharsets.UTF_8), null);
                            return;
                        }
                        Upload u = uploads.get(id);
                        Map<String, Object> m = new LinkedHashMap<>();
                        m.put("size", u != null && u.tmp.exists() ? u.tmp.length() : 0L);
                        m.put("done", false);
                        m.put("busy", u != null && u.busy);
                        json(r, 200, m);
                    }
                    return;
                }
                case "/api/info":
                    if (r.local) {
                        List<String> ips = lanIps();
                        List<String> urls = new ArrayList<>();
                        for (String ip : ips) urls.add(accessUrl(ip));
                        Map<String, Object> m = new LinkedHashMap<>();
                        m.put("url", urls.get(0));
                        m.put("urls", urls);
                        m.put("share", host.shareLabel());
                        m.put("free", host.shareDir().getUsableSpace());
                        m.put("platform", "android");
                        json(r, 200, m);
                        return;
                    }
                    break;
                case "/api/qr.svg":
                    if (r.local) {
                        String u = r.q("u", accessUrl(lanIps().get(0)));
                        send(r, 200, "image/svg+xml", Qr.svg(u).getBytes(StandardCharsets.UTF_8), null);
                        return;
                    }
                    break;
                default:
                    if (p.startsWith("/d/")) { download(r, pct(p.substring(3), false), r.q.containsKey("inline")); return; }
            }
            text(r, 404, "not found");
            return;
        }

        if (post) {
            try {
                switch (p) {
                    case "/api/upload": upload(r); return;
                    case "/api/zip": {                   // 表单提交 names=[...]（JSON），返回 zip 下载
                        String names = "[]";
                        for (String kv : readBody(r, 8 << 20).split("&")) {
                            int e = kv.indexOf('=');
                            if (e > 0 && pct(kv.substring(0, e), true).equals("names")) names = pct(kv.substring(e + 1), true);
                        }
                        Object o = Json.parse(names);
                        if (!(o instanceof List)) throw new IllegalArgumentException("names");
                        sendZip(r, (List<?>) o);
                        return;
                    }
                    case "/api/upload/cancel": {
                        String id = str(Json.obj(readBody(r, 1 << 20)).get("id"));
                        synchronized (lock) {
                            Upload u = uploads.get(id);
                            if (u != null) {
                                u.cancelled = true;
                                if (!u.busy) { uploads.remove(id); u.tmp.delete(); }
                            }
                        }
                        json(r, 200, ok());
                        return;
                    }
                    case "/api/delete": {
                        String name = str(Json.obj(readBody(r, 1 << 20)).get("name"));
                        File dir = host.shareDir();
                        File f = new File(dir, name);
                        if (!name.isEmpty() && validName(name) && f.isFile()) {
                            f.delete();
                            host.onFileChanged(f);
                            synchronized (lock) { meta.remove(name); save("meta.json", meta); }
                        }
                        json(r, 200, ok());
                        return;
                    }
                    case "/api/clear": {                 // 用完清空：快传收到/发出的文件 + 全部文字
                        readBody(r, 1 << 20);
                        int n = 0, tn;
                        long bytes = 0;
                        for (Map<String, Object> f : listFiles()) {
                            if (!"recv".equals(f.get("kind"))) continue;
                            File ff = new File(host.shareDir(), (String) f.get("name"));
                            long sz = ff.length();
                            if (ff.delete()) {
                                n++;
                                bytes += sz;
                                host.onFileChanged(ff);
                                synchronized (lock) { meta.remove(f.get("name")); }
                            }
                        }
                        synchronized (lock) {
                            tn = texts.size();
                            texts.clear();
                            save("meta.json", meta);
                            save("texts.json", texts);
                        }
                        Map<String, Object> m = ok();
                        m.put("files", n);
                        m.put("bytes", bytes);
                        m.put("texts", tn);
                        json(r, 200, m);
                        host.log("已清空 " + n + " 个文件、" + tn + " 条文字");
                        return;
                    }
                    case "/api/text": {
                        String t = str(Json.obj(readBody(r, 2 << 20)).get("text"));
                        if (!t.trim().isEmpty()) {
                            synchronized (lock) {
                                Map<String, Object> m = new LinkedHashMap<>();
                                m.put("id", randomHex(4));
                                m.put("text", t);
                                m.put("from", deviceOf(r));
                                m.put("t", System.currentTimeMillis() / 1000.0);
                                texts.add(m);
                                while (texts.size() > 200) texts.remove(0);
                                save("texts.json", texts);
                            }
                        }
                        json(r, 200, ok());
                        return;
                    }
                    case "/api/text/delete": {
                        String id = str(Json.obj(readBody(r, 1 << 20)).get("id"));
                        synchronized (lock) {
                            for (Iterator<Map<String, Object>> it = texts.iterator(); it.hasNext(); )
                                if (id.equals(it.next().get("id"))) it.remove();
                            save("texts.json", texts);
                        }
                        json(r, 200, ok());
                        return;
                    }
                    default:
                        break;
                }
            } catch (IllegalArgumentException e) {
                reject(r, 400, "bad request");
                return;
            }
            reject(r, 404, "not found");
            return;
        }
        reject(r, 400, "bad method");
    }

    private static Map<String, Object> ok() {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("ok", true);
        return m;
    }

    private static String str(Object o) { return o == null ? "" : String.valueOf(o); }

    // ------------------------------------------------------------------ 文件列表
    private List<Map<String, Object>> listFiles() {
        List<Map<String, Object>> out = new ArrayList<>();
        File[] fs = host.shareDir().listFiles();
        if (fs == null) return out;
        synchronized (lock) {
            for (File f : fs) {
                if (!f.isFile() || f.getName().startsWith(".")) continue;
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("name", f.getName());
                m.put("size", f.length());
                Object mi = meta.get(f.getName());
                double t = f.lastModified() / 1000.0;
                String from = "本机";
                if (mi instanceof Map) {
                    Object tt = ((Map<?, ?>) mi).get("t");
                    if (tt instanceof Number) t = ((Number) tt).doubleValue();
                    Object ff = ((Map<?, ?>) mi).get("from");
                    if (ff != null) from = ff.toString();
                }
                m.put("t", t);
                m.put("from", from);
                m.put("kind", mi instanceof Map ? "recv" : "other");   // recv = 快传收到/发出的（用完清空会删）
                out.add(m);
            }
        }
        Collections.sort(out, (a, b) -> Double.compare((Double) b.get("t"), (Double) a.get("t")));
        return out;
    }

    // ------------------------------------------------------------------ 上传（分块、可续传）
    private static final Pattern ID_RE = Pattern.compile("[A-Za-z0-9_-]{8,64}");

    private void upload(Req r) throws IOException {
        String id = r.q("id", "");
        long offset, total;
        try {
            offset = Long.parseLong(r.q("offset", "0"));
            total = Long.parseLong(r.q("total", "-1"));
        } catch (NumberFormatException e) { reject(r, 400, "bad request"); return; }
        long length = r.length;
        if (!ID_RE.matcher(id).matches() || offset < 0 || total < 0 || length < 0) { reject(r, 400, "bad request"); return; }

        Upload u;
        long size;
        synchronized (lock) {
            if (finished.containsKey(id)) {             // 已经传完，只是上次的回复丢了
                r.close = true;
                send(r, 200, "application/json; charset=utf-8", finished.get(id).getBytes(StandardCharsets.UTF_8), null);
                return;
            }
            u = uploads.get(id);
            if (u == null) {
                if (offset != 0) { conflict(r, 0, false); return; }
                File dir = host.shareDir();
                if (total > dir.getUsableSpace() - RESERVE) { reject(r, 507, "手机存储空间不足"); return; }
                u = new Upload();
                u.dir = dir;
                u.tmp = new File(dir, "." + id + ".part");
                u.name = safeName(r.q("name", "file"));
                u.total = total;
                new FileOutputStream(u.tmp).close();
                uploads.put(id, u);
            }
            if (u.busy) { conflict(r, u.tmp.length(), true); return; }
            size = u.tmp.length();
            if (offset != size || offset + length > u.total) { conflict(r, size, false); return; }
            u.busy = true;
        }

        boolean ok = true;
        try {
            recvToFile(r.in, u.tmp, length);
            r.length = 0;
        } catch (IOException e) {
            ok = false;
        }
        synchronized (lock) {
            u.busy = false;
            if (u.cancelled) {
                uploads.remove(id);
                u.tmp.delete();
                if (ok) reject(r, 410, "cancelled"); else r.close = true;
                return;
            }
            size = u.tmp.length();
        }
        if (!ok) { r.close = true; return; }
        if (size < u.total) {
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("size", size);
            m.put("done", false);
            json(r, 200, m);
            return;
        }
        try {
            long mt = (long) Double.parseDouble(r.q("mt", "0"));
            if (mt > 0) u.tmp.setLastModified(mt);           // 保留原文件的修改时间（部分手机不支持，忽略）
        } catch (Exception ignored) { }
        String who = deviceOf(r);
        String fin;
        File dest;
        synchronized (lock) {
            fin = uniqueName(u.dir, u.name);
            dest = new File(u.dir, fin);
            if (!u.tmp.renameTo(dest)) { reject(r, 500, "rename failed"); return; }
            uploads.remove(id);
            Map<String, Object> res = new LinkedHashMap<>();
            res.put("size", size);
            res.put("done", true);
            res.put("name", fin);
            finished.put(id, Json.enc(res));
            Map<String, Object> mi = new LinkedHashMap<>();
            mi.put("from", who);
            mi.put("t", System.currentTimeMillis() / 1000.0);
            meta.put(fin, mi);
            save("meta.json", meta);
        }
        host.onFileChanged(dest);
        final File crcFile = dest;
        pool.execute(() -> { try { fileCrc(crcFile); } catch (Exception ignored) { } });   // 先算好校验值，打包下载能立刻开始
        host.log("收到 " + fin + "（" + size + " 字节，来自 " + who + "）");
        send(r, 200, "application/json; charset=utf-8", finished.get(id).getBytes(StandardCharsets.UTF_8), null);
    }

    private void conflict(Req r, long size, boolean busy) throws IOException {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("size", size);
        m.put("busy", busy);
        if (r.length >= 0 && r.length <= 64L * 1024 * 1024) {   // 读完丢掉，回复才能可靠送达
            drain(r);
            json(r, 409, m);
        } else {
            r.close = true;
            json(r, 409, m);
        }
    }

    private static final byte[] POISON = new byte[0];

    /** 收网络和写存储在两个线程里同时进行；中途断开时已收到的字节都会写入，文件大小 = 已收字节数 */
    private static void recvToFile(InputStream in, File f, long length) throws IOException {
        final ArrayBlockingQueue<byte[]> q = new ArrayBlockingQueue<>(16);
        final IOException[] werr = {null};
        final FileOutputStream fos = new FileOutputStream(f, true);
        Thread wt = new Thread(() -> {
            try {
                while (true) {
                    byte[] b = q.take();
                    if (b == POISON) return;
                    if (werr[0] == null) {
                        try { fos.write(b); } catch (IOException e) { werr[0] = e; }
                    }
                }
            } catch (InterruptedException ignored) { }
        }, "qt-writer");
        wt.start();
        try {
            long rem = length;
            while (rem > 0 && werr[0] == null) {
                int want = (int) Math.min(CHUNK, rem);
                byte[] buf = new byte[want];
                int filled = 0;
                try {
                    while (filled < want) {
                        int n = in.read(buf, filled, want - filled);
                        if (n < 0) throw new EOFException("client disconnected");
                        filled += n;
                    }
                } finally {
                    if (filled > 0) putQuiet(q, filled == want ? buf : Arrays.copyOf(buf, filled));
                }
                rem -= filled;
            }
        } finally {
            putQuiet(q, POISON);
            try { wt.join(); } catch (InterruptedException ignored) { }
            fos.close();
        }
        if (werr[0] != null) throw werr[0];
    }

    private static void putQuiet(ArrayBlockingQueue<byte[]> q, byte[] b) {
        while (true) {
            try { q.put(b); return; } catch (InterruptedException ignored) { }
        }
    }

    // ------------------------------------------------------------------ 下载（支持 Range）
    private static final Pattern RANGE = Pattern.compile("bytes=(\\d*)-(\\d*)");

    private void download(Req r, String name, boolean inline) throws IOException {
        if (name.isEmpty() || !validName(name)) { text(r, 404, "not found"); return; }
        File f = new File(host.shareDir(), name);
        if (!f.isFile()) { text(r, 404, "not found"); return; }
        long size = f.length(), start = 0, end = size - 1;
        int code = 200;
        String rg = r.headers.get("range");
        Matcher m = rg == null ? null : RANGE.matcher(rg.trim());
        if (m != null && m.matches() && size > 0) {
            String a = m.group(1), b = m.group(2);
            if (!a.isEmpty()) {
                start = Long.parseLong(a);
                end = b.isEmpty() ? size - 1 : Math.min(Long.parseLong(b), size - 1);
            } else if (!b.isEmpty()) {
                start = Math.max(0, size - Long.parseLong(b));
            }
            if (start > end || start >= size) {
                Map<String, String> h = new LinkedHashMap<>();
                h.put("Content-Range", "bytes */" + size);
                send(r, 416, "text/plain", new byte[0], h);
                return;
            }
            code = 206;
        }
        String ascii = name.replaceAll("[^\\x20-\\x7e]", "_").replace('"', '_');
        Map<String, String> h = new LinkedHashMap<>();
        h.put("Accept-Ranges", "bytes");
        h.put("Cache-Control", "private, max-age=86400");
        h.put("Content-Disposition", (inline ? "inline" : "attachment") + "; filename=\"" + ascii + "\"; filename*=UTF-8''" + urlEncode(name));
        if (code == 206) h.put("Content-Range", "bytes " + start + "-" + end + "/" + size);
        long len = size == 0 ? 0 : end - start + 1;
        head(r, code, host.mime(name), len, h);
        if ("HEAD".equals(r.method) || len == 0) return;
        try (RandomAccessFile raf = new RandomAccessFile(f, "r")) {
            raf.seek(start);
            byte[] buf = new byte[256 * 1024];
            long rem = len;
            while (rem > 0) {
                int n = raf.read(buf, 0, (int) Math.min(buf.length, rem));
                if (n < 0) break;
                r.out.write(buf, 0, n);
                rem -= n;
            }
        }
    }

    // ------------------------------------------------------------------ 多选打包下载（zip，不压缩，原样存储）
    private static final long ZIP64_AT = Long.getLong("qt.zip64at", 0xFFFFFFFFL);   // 系统属性只供测试调小
    private static final int ZIP_ATTR = (0100644 << 16) | 0x20;                    // 普通文件 rw-r--r-- + 存档属性

    private static long num(Object o) { return o instanceof Number ? ((Number) o).longValue() : -1; }

    /** 文件的 CRC32（zip 需要）；按 大小+修改时间 缓存，同一个文件只读一遍 */
    private long fileCrc(File f) throws IOException {
        String k = f.getAbsolutePath();
        long size = f.length(), mt = f.lastModified();
        synchronized (lock) {
            Object c = crcs.get(k);
            if (c instanceof List && ((List<?>) c).size() == 3) {
                List<?> l = (List<?>) c;
                if (num(l.get(0)) == size && num(l.get(1)) == mt) return num(l.get(2));
            }
        }
        CRC32 crc = new CRC32();
        try (FileInputStream in = new FileInputStream(f)) {
            byte[] buf = new byte[1 << 20];
            for (int n; (n = in.read(buf)) > 0; ) crc.update(buf, 0, n);
        }
        synchronized (lock) {
            crcs.put(k, Arrays.<Object>asList(size, mt, crc.getValue()));
            for (Iterator<String> it = crcs.keySet().iterator(); it.hasNext(); ) if (!new File(it.next()).exists()) it.remove();
            save("crc.json", crcs);
        }
        return crc.getValue();
    }

    private static int[] dosTime(long ms) {
        Calendar c = Calendar.getInstance();
        c.setTimeInMillis(ms);
        int y = Math.max(1980, Math.min(2107, c.get(Calendar.YEAR)));
        return new int[]{(c.get(Calendar.HOUR_OF_DAY) << 11) | (c.get(Calendar.MINUTE) << 5) | (c.get(Calendar.SECOND) / 2),
                ((y - 1980) << 9) | ((c.get(Calendar.MONTH) + 1) << 5) | c.get(Calendar.DAY_OF_MONTH)};
    }

    private static ByteBuffer le(int n) { return ByteBuffer.allocate(n).order(ByteOrder.LITTLE_ENDIAN); }

    private static short u16(long v) { return (short) v; }

    private static int u32(long v) { return (int) v; }

    /** 事先算好总长度（浏览器能显示进度）；单个文件或总大小超过 4GB 时自动用 ZIP64 */
    private void sendZip(Req r, List<?> names) throws IOException {
        File dir = host.shareDir();
        List<String> ok = new ArrayList<>();
        for (Object o : names) {
            String n = str(o);
            if (!n.isEmpty() && validName(n) && !ok.contains(n) && new File(dir, n).isFile()) ok.add(n);
        }
        if (ok.isEmpty()) { text(r, 404, "没有可下载的文件（可能已被删除）"); return; }
        List<Object> parts = new ArrayList<>();       // byte[] 或 Object[]{File, 大小}
        ByteArrayOutputStream central = new ByteArrayOutputStream();
        long off = 0;
        for (String n : ok) {
            File f = new File(dir, n);
            long size = f.length(), crc = fileCrc(f);
            byte[] nb = n.getBytes(StandardCharsets.UTF_8);
            int[] dt = dosTime(f.lastModified());
            boolean big = size >= ZIP64_AT;
            int s32 = big ? -1 : u32(size);
            ByteBuffer lb = le(30 + nb.length + (big ? 20 : 0));
            lb.putInt(0x04034b50).putShort(u16(big ? 45 : 20)).putShort(u16(0x800)).putShort(u16(0))
              .putShort(u16(dt[0])).putShort(u16(dt[1])).putInt(u32(crc)).putInt(s32).putInt(s32)
              .putShort(u16(nb.length)).putShort(u16(big ? 20 : 0)).put(nb);
            if (big) lb.putShort(u16(1)).putShort(u16(16)).putLong(size).putLong(size);
            boolean bigOff = off >= ZIP64_AT;
            int k = (big ? 2 : 0) + (bigOff ? 1 : 0);
            int xlen = k > 0 ? 4 + 8 * k : 0;
            ByteBuffer cb = le(46 + nb.length + xlen);
            cb.putInt(0x02014b50).putShort(u16(45)).putShort(u16(k > 0 ? 45 : 20)).putShort(u16(0x800)).putShort(u16(0))
              .putShort(u16(dt[0])).putShort(u16(dt[1])).putInt(u32(crc)).putInt(s32).putInt(s32)
              .putShort(u16(nb.length)).putShort(u16(xlen)).putShort(u16(0)).putShort(u16(0)).putShort(u16(0))
              .putInt(ZIP_ATTR).putInt(bigOff ? -1 : u32(off)).put(nb);
            if (k > 0) {
                cb.putShort(u16(1)).putShort(u16(8 * k));
                if (big) cb.putLong(size).putLong(size);
                if (bigOff) cb.putLong(off);
            }
            central.write(cb.array());
            parts.add(lb.array());
            parts.add(new Object[]{f, size});
            off += lb.capacity() + size;
        }
        byte[] cd = central.toByteArray();
        long cdOff = off, cdLen = cd.length, cnt = ok.size();
        boolean z64 = cnt >= 0xFFFF || cdOff >= ZIP64_AT || cdLen >= ZIP64_AT;
        ByteBuffer tb = le(cd.length + (z64 ? 76 : 0) + 22);
        tb.put(cd);
        if (z64) {
            tb.putInt(0x06064b50).putLong(44).putShort(u16(45)).putShort(u16(45)).putInt(0).putInt(0)
              .putLong(cnt).putLong(cnt).putLong(cdLen).putLong(cdOff);
            tb.putInt(0x07064b50).putInt(0).putLong(cdOff + cdLen).putInt(1);
        }
        tb.putInt(0x06054b50).putShort(u16(0)).putShort(u16(0)).putShort(u16(Math.min(cnt, 0xFFFF))).putShort(u16(Math.min(cnt, 0xFFFF)))
          .putInt(cdLen >= ZIP64_AT ? -1 : u32(cdLen)).putInt(cdOff >= ZIP64_AT ? -1 : u32(cdOff)).putShort(u16(0));
        parts.add(tb.array());
        long total = 0;
        for (Object x : parts) total += x instanceof byte[] ? ((byte[]) x).length : (Long) ((Object[]) x)[1];

        String stamp = new java.text.SimpleDateFormat("yyyyMMdd-HHmmss", Locale.ROOT).format(new java.util.Date());
        Map<String, String> h = new LinkedHashMap<>();
        h.put("Content-Disposition", "attachment; filename=\"QuickTransfer-" + stamp + ".zip\"; filename*=UTF-8''"
                + urlEncode("快传-" + stamp + "-" + ok.size() + "个文件.zip"));
        head(r, 200, "application/zip", total, h);
        if ("HEAD".equals(r.method)) return;
        byte[] buf = new byte[256 * 1024];
        for (Object x : parts) {
            if (x instanceof byte[]) { r.out.write((byte[]) x); continue; }
            File f = (File) ((Object[]) x)[0];
            long rem = (Long) ((Object[]) x)[1];
            try (FileInputStream in = new FileInputStream(f)) {
                while (rem > 0) {
                    int n = in.read(buf, 0, (int) Math.min(buf.length, rem));
                    if (n < 0) { r.close = true; throw new IOException("file shrank while zipping"); }
                    r.out.write(buf, 0, n);
                    rem -= n;
                }
            }
        }
    }

    // ------------------------------------------------------------------ 工具
    private static final Pattern BAD = Pattern.compile("[<>:\"/\\\\|?*\\x00-\\x1f]");

    static String safeName(String n) {
        n = n.replace('\\', '/');
        n = n.substring(n.lastIndexOf('/') + 1);
        n = BAD.matcher(n).replaceAll("_").trim();
        while (n.startsWith(".")) n = n.substring(1);
        while (n.endsWith(".")) n = n.substring(0, n.length() - 1);
        n = n.trim();
        if (n.isEmpty()) n = "file";
        byte[] b = n.getBytes(StandardCharsets.UTF_8);
        if (b.length > 200) {                           // 安卓文件名上限 255 字节
            int dot = n.lastIndexOf('.');
            String ext = dot > 0 && n.length() - dot <= 10 ? n.substring(dot) : "";
            String root = n.substring(0, n.length() - ext.length());
            while ((root + ext).getBytes(StandardCharsets.UTF_8).length > 200) root = root.substring(0, root.length() - 1);
            n = root + ext;
        }
        return n;
    }

    private static boolean validName(String n) {
        return !n.contains("/") && !n.contains("\\") && !n.startsWith(".") && !n.equals("..");
    }

    private static String uniqueName(File dir, String n) {
        int dot = n.lastIndexOf('.');
        String root = dot > 0 ? n.substring(0, dot) : n, ext = dot > 0 ? n.substring(dot) : "";
        String cand = n;
        for (int i = 1; new File(dir, cand).exists(); i++) cand = root + " (" + i + ")" + ext;
        return cand;
    }

    private static String deviceOf(Req r) {
        if (r.local) return "本机";
        String ua = r.h("user-agent");
        if (ua.contains("iPhone")) return "iPhone";
        if (ua.contains("iPad")) return "iPad";
        if (ua.contains("Android")) return "安卓";
        if (ua.contains("Windows")) return "电脑";
        if (ua.contains("Macintosh")) return "Mac";
        return "设备";
    }

    private String randomToken(int n) {
        String a = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789";
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < n; i++) sb.append(a.charAt(rnd.nextInt(a.length())));
        return sb.toString();
    }

    private String randomHex(int bytes) {
        byte[] b = new byte[bytes];
        rnd.nextBytes(b);
        StringBuilder sb = new StringBuilder();
        for (byte x : b) sb.append(String.format("%02x", x));
        return sb.toString();
    }

    private static String readText(File f) throws IOException {
        try (FileInputStream in = new FileInputStream(f)) {
            ByteArrayOutputStream b = new ByteArrayOutputStream();
            byte[] buf = new byte[16 * 1024];
            for (int n; (n = in.read(buf)) > 0; ) b.write(buf, 0, n);
            return new String(b.toByteArray(), StandardCharsets.UTF_8);
        }
    }

    private static void writeBytes(File f, byte[] data) throws IOException {
        try (FileOutputStream out = new FileOutputStream(f)) { out.write(data); }
    }

    private void save(String name, Object o) {
        try {
            File f = new File(host.dataDir(), name), tmp = new File(host.dataDir(), name + ".tmp");
            writeBytes(tmp, Json.enc(o).getBytes(StandardCharsets.UTF_8));
            if (!tmp.renameTo(f)) { f.delete(); tmp.renameTo(f); }
        } catch (IOException ignored) { }
    }
}
