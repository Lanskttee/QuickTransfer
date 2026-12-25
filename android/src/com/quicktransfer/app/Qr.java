package com.quicktransfer.app;

import java.nio.charset.StandardCharsets;

/** 二维码生成（Byte 模式，纠错等级 M，版本 1~9），与电脑版 quicktransfer.py 中的算法相同 */
final class Qr {
    private Qr() {}

    private static final int[] ECC = {0, 10, 16, 26, 18, 24, 16, 18, 22, 22};
    private static final int[] BLK = {0, 1, 1, 1, 2, 2, 4, 4, 4, 5};

    private static int mul(int x, int y) {
        int z = 0;
        for (int i = 7; i >= 0; i--) {
            z = (z << 1) ^ ((z >>> 7) * 0x11D);
            z ^= ((y >>> i) & 1) * x;
        }
        return z;
    }

    private static int[] divisor(int deg) {
        int[] r = new int[deg];
        r[deg - 1] = 1;
        int root = 1;
        for (int k = 0; k < deg; k++) {
            for (int j = 0; j < deg; j++) {
                r[j] = mul(r[j], root);
                if (j + 1 < deg) r[j] ^= r[j + 1];
            }
            root = mul(root, 2);
        }
        return r;
    }

    private static int[] remainder(int[] data, int[] div) {
        int[] r = new int[div.length];
        for (int b : data) {
            int f = b ^ r[0];
            System.arraycopy(r, 1, r, 0, r.length - 1);
            r[r.length - 1] = 0;
            for (int i = 0; i < div.length; i++) r[i] ^= mul(div[i], f);
        }
        return r;
    }

    private static int rawModules(int ver) {
        int r = (16 * ver + 128) * ver + 64;
        if (ver >= 2) {
            int n = ver / 7 + 2;
            r -= (25 * n - 10) * n - 55;
            if (ver >= 7) r -= 36;
        }
        return r;
    }

    private static boolean[][] mod, fn;
    private static int size;

    static synchronized boolean[][] matrix(String text) {
        byte[] data = text.getBytes(StandardCharsets.UTF_8);
        int ver, cap = 0;
        for (ver = 1; ver < 10; ver++) {
            cap = rawModules(ver) / 8 - ECC[ver] * BLK[ver];
            if (12 + data.length * 8 <= cap * 8) break;
        }
        if (ver >= 10) throw new IllegalArgumentException("text too long for QR");

        int capBits = cap * 8;
        boolean[] bits = new boolean[capBits];
        int[] n = {0};
        append(bits, n, 4, 4);
        append(bits, n, data.length, 8);
        for (byte b : data) append(bits, n, b & 0xFF, 8);
        append(bits, n, 0, Math.min(4, capBits - n[0]));
        append(bits, n, 0, (8 - n[0] % 8) % 8);
        int pad = 0xEC;
        while (n[0] < capBits) { append(bits, n, pad, 8); pad ^= 0xEC ^ 0x11; }
        int[] cw = new int[cap];
        for (int i = 0; i < capBits; i++) if (bits[i]) cw[i >> 3] |= 1 << (7 - (i & 7));

        int nb = BLK[ver], ecl = ECC[ver];
        int raw = rawModules(ver) / 8;
        int nshort = nb - raw % nb, shortLen = raw / nb;
        int[] div = divisor(ecl);
        int[][] blocks = new int[nb][];
        int k = 0;
        for (int i = 0; i < nb; i++) {
            int dlen = shortLen - ecl + (i < nshort ? 0 : 1);
            int[] d = new int[dlen];
            System.arraycopy(cw, k, d, 0, dlen);
            k += dlen;
            int[] e = remainder(d, div);
            int[] blk = new int[shortLen + 1];
            System.arraycopy(d, 0, blk, 0, dlen);
            System.arraycopy(e, 0, blk, shortLen + 1 - ecl, ecl);   // 短块在数据后补一个占位 0
            blocks[i] = blk;
        }
        int[] fin = new int[raw];
        int fi = 0;
        for (int i = 0; i < shortLen + 1; i++)
            for (int j = 0; j < nb; j++)
                if (i != shortLen - ecl || j >= nshort) fin[fi++] = blocks[j][i];

        size = ver * 4 + 17;
        mod = new boolean[size][size];
        fn = new boolean[size][size];
        for (int i = 0; i < size; i++) { set(6, i, i % 2 == 0); set(i, 6, i % 2 == 0); }
        int[][] finders = {{3, 3}, {size - 4, 3}, {3, size - 4}};
        for (int[] c : finders)
            for (int dy = -4; dy <= 4; dy++)
                for (int dx = -4; dx <= 4; dx++) {
                    int x = c[0] + dx, y = c[1] + dy;
                    int dist = Math.max(Math.abs(dx), Math.abs(dy));
                    if (x >= 0 && x < size && y >= 0 && y < size) set(x, y, dist != 2 && dist != 4);
                }
        if (ver > 1) {
            int na = ver / 7 + 2;
            int step = (ver * 8 + na * 3 + 5) / (na * 4 - 4) * 2;
            int[] pos = new int[na];
            pos[0] = 6;
            for (int i = 0; i < na - 1; i++) pos[na - 1 - i] = size - 7 - i * step;
            for (int i = 0; i < na; i++)
                for (int j = 0; j < na; j++) {
                    if ((i == 0 && j == 0) || (i == 0 && j == na - 1) || (i == na - 1 && j == 0)) continue;
                    for (int dy = -2; dy <= 2; dy++)
                        for (int dx = -2; dx <= 2; dx++)
                            set(pos[i] + dx, pos[j] + dy, Math.max(Math.abs(dx), Math.abs(dy)) != 1);
                }
        }
        drawFormat(mod, 0);
        if (ver >= 7) {
            int r = ver;
            for (int i = 0; i < 12; i++) r = (r << 1) ^ ((r >>> 11) * 0x1F25);
            int b = (ver << 12) | r;
            for (int i = 0; i < 18; i++) {
                boolean bit = ((b >>> i) & 1) == 1;
                int a = size - 11 + i % 3, c = i / 3;
                set(a, c, bit);
                set(c, a, bit);
            }
        }

        int i = 0, total = fin.length * 8;
        for (int right = size - 1; right >= 1; right -= 2) {
            if (right == 6) right = 5;
            for (int vert = 0; vert < size; vert++)
                for (int j = 0; j < 2; j++) {
                    int x = right - j;
                    boolean up = ((right + 1) & 2) == 0;
                    int y = up ? size - 1 - vert : vert;
                    if (!fn[y][x] && i < total) {
                        mod[y][x] = ((fin[i >> 3] >>> (7 - (i & 7))) & 1) == 1;
                        i++;
                    }
                }
        }

        boolean[][] best = null;
        int bestP = Integer.MAX_VALUE;
        for (int m = 0; m < 8; m++) {
            boolean[][] mm = new boolean[size][];
            for (int y = 0; y < size; y++) mm[y] = mod[y].clone();
            for (int y = 0; y < size; y++)
                for (int x = 0; x < size; x++)
                    if (!fn[y][x] && mask(m, x, y)) mm[y][x] = !mm[y][x];
            drawFormat(mm, m);
            int p = penalty(mm);
            if (p < bestP) { bestP = p; best = mm; }
        }
        return best;
    }

    private static void append(boolean[] bits, int[] n, int v, int len) {
        for (int i = len - 1; i >= 0; i--) bits[n[0]++] = ((v >>> i) & 1) == 1;
    }

    private static void set(int x, int y, boolean d) { mod[y][x] = d; fn[y][x] = true; }

    private static void setIn(boolean[][] m, int x, int y, boolean d) { m[y][x] = d; fn[y][x] = true; }

    private static void drawFormat(boolean[][] m, int msk) {
        int d = msk;            // M 级格式位 = 00
        int r = d;
        for (int i = 0; i < 10; i++) r = (r << 1) ^ ((r >>> 9) * 0x537);
        int b = ((d << 10) | r) ^ 0x5412;
        for (int i = 0; i < 6; i++) setIn(m, 8, i, bit(b, i));
        setIn(m, 8, 7, bit(b, 6));
        setIn(m, 8, 8, bit(b, 7));
        setIn(m, 7, 8, bit(b, 8));
        for (int i = 9; i < 15; i++) setIn(m, 14 - i, 8, bit(b, i));
        for (int i = 0; i < 8; i++) setIn(m, size - 1 - i, 8, bit(b, i));
        for (int i = 8; i < 15; i++) setIn(m, 8, size - 15 + i, bit(b, i));
        setIn(m, 8, size - 8, true);
    }

    private static boolean bit(int v, int i) { return ((v >>> i) & 1) == 1; }

    private static boolean mask(int m, int x, int y) {
        switch (m) {
            case 0: return (x + y) % 2 == 0;
            case 1: return y % 2 == 0;
            case 2: return x % 3 == 0;
            case 3: return (x + y) % 3 == 0;
            case 4: return (x / 3 + y / 2) % 2 == 0;
            case 5: return x * y % 2 + x * y % 3 == 0;
            case 6: return (x * y % 2 + x * y % 3) % 2 == 0;
            default: return ((x + y) % 2 + x * y % 3) % 2 == 0;
        }
    }

    private static int penalty(boolean[][] m) {
        int p = 0;
        for (int pass = 0; pass < 2; pass++)
            for (int a = 0; a < size; a++) {
                StringBuilder line = new StringBuilder(size);
                for (int b = 0; b < size; b++) line.append((pass == 0 ? m[a][b] : m[b][a]) ? '1' : '0');
                String s = line.toString();
                int run = 1;
                for (int b = 1; b <= size; b++) {
                    if (b < size && s.charAt(b) == s.charAt(b - 1)) run++;
                    else { if (run >= 5) p += 3 + run - 5; run = 1; }
                }
                p += 40 * (count(s, "00001011101") + count(s, "10111010000"));
            }
        for (int y = 0; y < size - 1; y++)
            for (int x = 0; x < size - 1; x++)
                if (m[y][x] == m[y][x + 1] && m[y][x] == m[y + 1][x] && m[y][x] == m[y + 1][x + 1]) p += 3;
        int dark = 0;
        for (boolean[] row : m) for (boolean v : row) if (v) dark++;
        int tot = size * size;
        p += ((Math.abs(dark * 20 - tot * 10) + tot - 1) / tot - 1) * 10;
        return p;
    }

    private static int count(String s, String pat) {
        int c = 0;
        for (int i = s.indexOf(pat); i >= 0; i = s.indexOf(pat, i + 1)) c++;
        return c;
    }

    static String svg(String text) {
        boolean[][] m = matrix(text);
        int n = m.length, q = 4, s = n + 2 * q;
        StringBuilder sb = new StringBuilder();
        sb.append("<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 ").append(s).append(' ').append(s)
          .append("\" shape-rendering=\"crispEdges\"><rect width=\"100%\" height=\"100%\" fill=\"#fff\"/><path d=\"");
        for (int y = 0; y < n; y++)
            for (int x = 0; x < n; x++)
                if (m[y][x]) sb.append('M').append(x + q).append(',').append(y + q).append("h1v1h-1z");
        sb.append("\" fill=\"#000\"/></svg>");
        return sb.toString();
    }
}
