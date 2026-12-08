package dev.amenur.aiusagewidget;

import android.content.Context;
import android.content.SharedPreferences;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

public final class UsageStore {
    public static final String PREFS = "ai_usage_widget_prefs";
    public static final String DEFAULT_SERVER_URL = BuildConfig.DEFAULT_SERVER_URL;
    private static final String KEY_SERVER_URL = "server_url";
    private static final String KEY_RANGE = "selected_range";
    private static final String KEY_CACHE_PREFIX = "cache_json_";
    private static final String KEY_LAST_SYNC_PREFIX = "last_sync_ms_";
    private static final String KEY_LAST_ERR = "last_error";

    private UsageStore() {}

    private static SharedPreferences prefs(Context ctx) {
        return ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    public static String getServerUrl(Context ctx) {
        String raw = prefs(ctx).getString(KEY_SERVER_URL, DEFAULT_SERVER_URL);
        if (raw == null || raw.trim().isEmpty()) {
            return DEFAULT_SERVER_URL;
        }
        String s = raw.trim();
        while (s.endsWith("/")) {
            s = s.substring(0, s.length() - 1);
        }
        return s;
    }

    public static void setServerUrl(Context ctx, String url) {
        String cleaned = (url == null ? DEFAULT_SERVER_URL : url.trim());
        while (cleaned.endsWith("/")) {
            cleaned = cleaned.substring(0, cleaned.length() - 1);
        }
        if (cleaned.isEmpty()) {
            cleaned = DEFAULT_SERVER_URL;
        }
        prefs(ctx).edit().putString(KEY_SERVER_URL, cleaned).apply();
    }

    public static String getSelectedRange(Context ctx) {
        String r = prefs(ctx).getString(KEY_RANGE, "7d");
        if (!"today".equals(r) && !"7d".equals(r) && !"30d".equals(r)) {
            return "7d";
        }
        return r;
    }

    public static void setSelectedRange(Context ctx, String range) {
        if ("today".equals(range) || "7d".equals(range) || "30d".equals(range)) {
            prefs(ctx).edit().putString(KEY_RANGE, range).apply();
        }
    }

    public static String getCachedJson(Context ctx, String range) {
        return prefs(ctx).getString(KEY_CACHE_PREFIX + range, null);
    }

    public static long getLastSyncMs(Context ctx, String range) {
        return prefs(ctx).getLong(KEY_LAST_SYNC_PREFIX + range, 0L);
    }

    public static String getLastError(Context ctx) {
        return prefs(ctx).getString(KEY_LAST_ERR, null);
    }

    public static FetchResult fetchAndCache(Context ctx, String range, boolean force) {
        String baseUrl = getServerUrl(ctx);
        String endpoint = baseUrl + "/api/usage?range=" + range + (force ? "&force=1" : "");
        HttpURLConnection conn = null;
        try {
            URL url = new URL(endpoint);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(5000);
            conn.setReadTimeout(8000);
            conn.setUseCaches(false);
            int code = conn.getResponseCode();
            if (code != 200) {
                String err = "HTTP " + code;
                prefs(ctx).edit().putString(KEY_LAST_ERR, err).apply();
                return new FetchResult(false, getCachedJson(ctx, range), err);
            }
            StringBuilder sb = new StringBuilder();
            try (BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8))) {
                String line;
                while ((line = br.readLine()) != null) {
                    sb.append(line);
                }
            }
            String body = sb.toString();
            prefs(ctx).edit()
                    .putString(KEY_CACHE_PREFIX + range, body)
                    .putLong(KEY_LAST_SYNC_PREFIX + range, System.currentTimeMillis())
                    .remove(KEY_LAST_ERR)
                    .apply();
            return new FetchResult(true, body, null);
        } catch (Exception e) {
            String msg = e.getClass().getSimpleName();
            if (e.getMessage() != null && !e.getMessage().isEmpty()) {
                msg = e.getMessage();
            }
            prefs(ctx).edit().putString(KEY_LAST_ERR, msg).apply();
            return new FetchResult(false, getCachedJson(ctx, range), msg);
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
    }

    public static final class FetchResult {
        public final boolean online;
        public final String json;
        public final String error;

        public FetchResult(boolean online, String json, String error) {
            this.online = online;
            this.json = json;
            this.error = error;
        }
    }
}
