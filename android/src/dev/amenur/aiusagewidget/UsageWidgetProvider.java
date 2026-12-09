package dev.amenur.aiusagewidget;

import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobScheduler;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.RectF;
import android.net.Uri;
import android.os.Bundle;
import android.util.TypedValue;
import android.view.View;
import android.widget.RemoteViews;

import org.json.JSONArray;
import org.json.JSONObject;

public class UsageWidgetProvider extends AppWidgetProvider {
    public static final String ACTION_REFRESH = "dev.amenur.aiusagewidget.ACTION_REFRESH";
    public static final String ACTION_SET_RANGE = "dev.amenur.aiusagewidget.ACTION_SET_RANGE";
    public static final String EXTRA_RANGE = "range";
    private static final int JOB_ID = 8787;
    private static final int MAX_SPEC_VERSION = 2;

    private static final int[] ROW_CONTAINER_IDS = {
            R.id.row_0, R.id.row_1, R.id.row_2, R.id.row_3, R.id.row_4
    };
    private static final int[] ROW_TITLE_IDS = {
            R.id.row_0_title, R.id.row_1_title, R.id.row_2_title, R.id.row_3_title, R.id.row_4_title
    };
    private static final int[] ROW_METRIC_IDS = {
            R.id.row_0_metric, R.id.row_1_metric, R.id.row_2_metric, R.id.row_3_metric, R.id.row_4_metric
    };
    private static final int[] ROW_BAR_IDS = {
            R.id.row_0_bar, R.id.row_1_bar, R.id.row_2_bar, R.id.row_3_bar, R.id.row_4_bar
    };
    private static final int[] ROW_SUB_IDS = {
            R.id.row_0_sub, R.id.row_1_sub, R.id.row_2_sub, R.id.row_3_sub, R.id.row_4_sub
    };

    @Override
    public void onEnabled(Context context) {
        super.onEnabled(context);
        schedulePeriodicRefresh(context);
    }

    @Override
    public void onDisabled(Context context) {
        super.onDisabled(context);
        JobScheduler js = (JobScheduler) context.getSystemService(Context.JOB_SCHEDULER_SERVICE);
        if (js != null) {
            js.cancel(JOB_ID);
        }
    }

    @Override
    public void onUpdate(Context context, AppWidgetManager appWidgetManager, int[] appWidgetIds) {
        schedulePeriodicRefresh(context);
        // Immediately render cached state so the widget never flashes empty
        String range = UsageStore.getSelectedRange(context);
        String cached = UsageStore.getCachedJson(context, range);
        if (cached != null) {
            pushToAllWidgets(context, range, cached, true, null);
        }
        triggerAsyncFetch(context, range, false, goAsync());
    }

    @Override
    public void onReceive(Context context, Intent intent) {
        String action = intent != null ? intent.getAction() : null;
        if (ACTION_REFRESH.equals(action)) {
            String range = UsageStore.getSelectedRange(context);
            pushStatusHint(context, range, "Actualizando…");
            triggerAsyncFetch(context, range, true, goAsync());
            return;
        }
        if (ACTION_SET_RANGE.equals(action)) {
            String newRange = intent.getStringExtra(EXTRA_RANGE);
            if (newRange != null) {
                UsageStore.setSelectedRange(context, newRange);
                String cached = UsageStore.getCachedJson(context, newRange);
                if (cached != null) {
                    pushToAllWidgets(context, newRange, cached, true, "Actualizando…");
                } else {
                    pushStatusHint(context, newRange, "Cargando " + newRange + "…");
                }
                triggerAsyncFetch(context, newRange, false, goAsync());
            }
            return;
        }
        super.onReceive(context, intent);
    }

    public static void schedulePeriodicRefresh(Context context) {
        JobScheduler js = (JobScheduler) context.getSystemService(Context.JOB_SCHEDULER_SERVICE);
        if (js == null) return;
        ComponentName svc = new ComponentName(context, RefreshJobService.class);
        JobInfo job = new JobInfo.Builder(JOB_ID, svc)
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPeriodic(15 * 60 * 1000L)
                .build();
        js.schedule(job);
    }

    public static void fetchAndRenderSync(Context context, String range, boolean force) {
        UsageStore.FetchResult res = UsageStore.fetchAndCache(context, range, force);
        pushToAllWidgets(context, range, res.json, res.online, res.online ? null : "Caché (PC dormido)");
    }

    private static void triggerAsyncFetch(
            final Context context,
            final String range,
            final boolean force,
            final PendingResult pendingResult) {
        final Context appCtx = context.getApplicationContext();
        new Thread(() -> {
            try {
                fetchAndRenderSync(appCtx, range, force);
            } finally {
                if (pendingResult != null) {
                    pendingResult.finish();
                }
            }
        }).start();
    }

    private static void pushStatusHint(Context context, String range, String statusText) {
        String cached = UsageStore.getCachedJson(context, range);
        pushToAllWidgets(context, range, cached, true, statusText);
    }

    @Override
    public void onAppWidgetOptionsChanged(
            Context context, AppWidgetManager appWidgetManager, int appWidgetId, Bundle newOptions) {
        super.onAppWidgetOptionsChanged(context, appWidgetManager, appWidgetId, newOptions);
        String range = UsageStore.getSelectedRange(context);
        String cached = UsageStore.getCachedJson(context, range);
        RemoteViews views = buildRemoteViews(context, range, cached, true, null, newOptions);
        appWidgetManager.updateAppWidget(appWidgetId, views);
    }

    public static void pushToAllWidgets(
            Context context,
            String range,
            String jsonStr,
            boolean online,
            String statusOverride) {
        AppWidgetManager mgr = AppWidgetManager.getInstance(context);
        int[] ids = mgr.getAppWidgetIds(new ComponentName(context, UsageWidgetProvider.class));
        if (ids == null || ids.length == 0) return;

        for (int id : ids) {
            Bundle opts = mgr.getAppWidgetOptions(id);
            RemoteViews views = buildRemoteViews(context, range, jsonStr, online, statusOverride, opts);
            mgr.updateAppWidget(id, views);
        }
    }

    private static RemoteViews buildRemoteViews(
            Context context,
            String range,
            String jsonStr,
            boolean online,
            String statusOverride,
            Bundle widgetOptions) {
        RemoteViews rv = new RemoteViews(context.getPackageName(), R.layout.widget_usage);

        // Adaptive typography based on widget height in dp so both compact (4x3) and tall (4x5) look great
        int minHeightDp = widgetOptions != null
                ? widgetOptions.getInt(AppWidgetManager.OPTION_APPWIDGET_MIN_HEIGHT, 360)
                : 360;
        boolean compact = minHeightDp > 0 && minHeightDp < 270;
        boolean tall = minHeightDp >= 420;
        float costSp = compact ? 22f : (tall ? 31f : 27f);
        float tokHeaderSp = compact ? 11.5f : (tall ? 14f : 13f);
        float titleSp = compact ? 13f : (tall ? 17f : 15.5f);
        float metricSp = compact ? 12.5f : (tall ? 16.5f : 15f);
        float subSp = compact ? 11f : (tall ? 14f : 13f);
        float footerSp = compact ? 11f : (tall ? 13f : 12f);

        rv.setTextViewTextSize(R.id.tv_total_cost, TypedValue.COMPLEX_UNIT_SP, costSp);
        rv.setTextViewTextSize(R.id.tv_total_tokens, TypedValue.COMPLEX_UNIT_SP, tokHeaderSp);
        rv.setTextViewTextSize(R.id.tv_footer_status, TypedValue.COMPLEX_UNIT_SP, footerSp);
        rv.setTextViewTextSize(R.id.tv_footer_detail, TypedValue.COMPLEX_UNIT_SP, footerSp);
        for (int i = 0; i < ROW_CONTAINER_IDS.length; i++) {
            rv.setTextViewTextSize(ROW_TITLE_IDS[i], TypedValue.COMPLEX_UNIT_SP, titleSp);
            rv.setTextViewTextSize(ROW_METRIC_IDS[i], TypedValue.COMPLEX_UNIT_SP, metricSp);
            rv.setTextViewTextSize(ROW_SUB_IDS[i], TypedValue.COMPLEX_UNIT_SP, subSp);
        }

        // Bind interactive buttons (no app launch!)
        rv.setOnClickPendingIntent(R.id.btn_today, makeRangeIntent(context, "today", 101));
        rv.setOnClickPendingIntent(R.id.btn_7d, makeRangeIntent(context, "7d", 102));
        rv.setOnClickPendingIntent(R.id.btn_30d, makeRangeIntent(context, "30d", 103));
        PendingIntent refreshPi = makeRefreshIntent(context, 104);
        rv.setOnClickPendingIntent(R.id.btn_refresh, refreshPi);
        rv.setOnClickPendingIntent(R.id.header_totals, refreshPi);
        for (int rowId : ROW_CONTAINER_IDS) {
            rv.setOnClickPendingIntent(rowId, refreshPi);
        }

        // Optional tap on footer opens the full dashboard in browser
        String dashUrl = UsageStore.getServerUrl(context) + "/?range=" + range;
        Intent browse = new Intent(Intent.ACTION_VIEW, Uri.parse(dashUrl));
        PendingIntent browsePi = PendingIntent.getActivity(
                context, 201, browse, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        rv.setOnClickPendingIntent(R.id.footer_bar, browsePi);

        // Highlight active range pill
        stylePill(rv, R.id.btn_today, "today".equals(range));
        stylePill(rv, R.id.btn_7d, "7d".equals(range));
        stylePill(rv, R.id.btn_30d, "30d".equals(range));

        if (jsonStr == null || jsonStr.isEmpty()) {
            rv.setTextViewText(R.id.tv_total_cost, "Sin conexión");
            rv.setTextViewText(R.id.tv_total_tokens, UsageStore.getServerUrl(context));
            for (int id : ROW_CONTAINER_IDS) {
                rv.setViewVisibility(id, View.GONE);
            }
            String err = statusOverride != null ? statusOverride : UsageStore.getLastError(context);
            rv.setTextViewText(R.id.tv_footer_status, err != null ? err : "Activa Tailscale y toca ↻");
            return rv;
        }

        try {
            JSONObject root = new JSONObject(jsonStr);
            int specVersion = root.optInt("spec_version", 1);
            if (specVersion > MAX_SPEC_VERSION) {
                rv.setTextViewText(R.id.tv_total_cost, "Actualiza APK");
                rv.setTextViewText(R.id.tv_total_tokens, "Spec v" + specVersion + " requiere nueva versión");
                for (int id : ROW_CONTAINER_IDS) {
                    rv.setViewVisibility(id, View.GONE);
                }
                rv.setTextViewText(R.id.tv_footer_status, "Toca Detalle ↗ para descargar el nuevo APK");
                return rv;
            }

            JSONObject totals = root.optJSONObject("totals");
            String totalCost = totals != null ? totals.optString("cost_text", "$0.00") : "$0.00";
            String totalTokens = totals != null ? totals.optString("tokens_text", "0 tok") : "0 tok";
            String rangeLabel = root.optString("range_label", range);
            boolean partial = root.optBoolean("partial", false);
            String host = root.optString("host", "server");
            String hhmm = root.optString("generated_at_hhmm", "");

            rv.setTextViewText(R.id.tv_total_cost, totalCost);
            rv.setTextViewText(R.id.tv_total_tokens, totalTokens + " · " + rangeLabel + (partial ? " · parcial" : ""));

            JSONArray rows = root.optJSONArray("widget_rows");
            int count = rows != null ? rows.length() : 0;
            for (int i = 0; i < ROW_CONTAINER_IDS.length; i++) {
                if (i >= count) {
                    rv.setViewVisibility(ROW_CONTAINER_IDS[i], View.GONE);
                    continue;
                }
                rv.setViewVisibility(ROW_CONTAINER_IDS[i], View.VISIBLE);
                JSONObject row = rows.getJSONObject(i);
                String name = row.optString("name", "");
                String model = row.optString("model", "");
                String costText = row.optString("cost_text", "N/D");
                String tokText = row.optString("tokens_text", "N/D").replace(" tok", "");
                String quotaText = row.optString("quota_text", "");
                String accentHex = row.optString("accent", "#38BDF8");
                String barMode = row.optString("bar_mode", "none");
                String state = row.optString("state", "fresh");
                boolean hasBar = row.optBoolean("has_bar", false) && !row.isNull("bar_percent");

                String title = (model.isEmpty() || "—".equals(model)) ? name : (name + " · " + model);
                rv.setTextViewText(ROW_TITLE_IDS[i], title);
                String metric = "N/D".equals(costText) && "N/D".equals(tokText) ? "N/D" : (costText + " · " + tokText);
                rv.setTextViewText(ROW_METRIC_IDS[i], metric);
                rv.setTextViewText(ROW_SUB_IDS[i], quotaText);

                if ("unavailable".equals(state)) {
                    rv.setTextColor(ROW_TITLE_IDS[i], Color.parseColor("#94A3B8"));
                    rv.setTextColor(ROW_METRIC_IDS[i], Color.parseColor("#94A3B8"));
                    rv.setTextColor(ROW_SUB_IDS[i], Color.parseColor("#FCA5A5"));
                } else if ("stale".equals(state)) {
                    rv.setTextColor(ROW_TITLE_IDS[i], Color.parseColor("#E2E8F0"));
                    rv.setTextColor(ROW_METRIC_IDS[i], Color.parseColor("#F8FAFC"));
                    rv.setTextColor(ROW_SUB_IDS[i], Color.parseColor("#FCD34D"));
                } else {
                    rv.setTextColor(ROW_TITLE_IDS[i], Color.parseColor("#F1F5F9"));
                    rv.setTextColor(ROW_METRIC_IDS[i], Color.parseColor("#FFFFFF"));
                    rv.setTextColor(ROW_SUB_IDS[i], Color.parseColor("#B6C2D9"));
                }

                if (hasBar) {
                    int barPct = Math.max(0, Math.min(100, row.optInt("bar_percent", 0)));
                    int barColor = resolveBarColor(barMode, barPct, accentHex);
                    rv.setViewVisibility(ROW_BAR_IDS[i], View.VISIBLE);
                    rv.setImageViewBitmap(ROW_BAR_IDS[i], makeProgressBitmap(barPct, barColor));
                } else {
                    rv.setViewVisibility(ROW_BAR_IDS[i], View.GONE);
                }
            }

            if (statusOverride != null) {
                rv.setTextViewText(R.id.tv_footer_status, statusOverride + (hhmm.isEmpty() ? "" : " · " + hhmm));
            } else if (!online) {
                rv.setTextViewText(R.id.tv_footer_status, "Caché · " + hhmm + " (sin conexión)");
            } else {
                rv.setTextViewText(R.id.tv_footer_status, host + " · " + hhmm);
            }
        } catch (Exception e) {
            rv.setTextViewText(R.id.tv_footer_status, "Error JSON: " + e.getMessage());
        }

        return rv;
    }

    private static void stylePill(RemoteViews rv, int viewId, boolean active) {
        rv.setInt(viewId, "setBackgroundResource", active ? R.drawable.pill_active : R.drawable.pill_idle);
        rv.setTextColor(viewId, active ? Color.parseColor("#EEF2FF") : Color.parseColor("#94A3B8"));
    }

    private static PendingIntent makeRangeIntent(Context context, String range, int reqCode) {
        Intent intent = new Intent(context, UsageWidgetProvider.class);
        intent.setAction(ACTION_SET_RANGE);
        intent.putExtra(EXTRA_RANGE, range);
        return PendingIntent.getBroadcast(
                context, reqCode, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private static PendingIntent makeRefreshIntent(Context context, int reqCode) {
        Intent intent = new Intent(context, UsageWidgetProvider.class);
        intent.setAction(ACTION_REFRESH);
        return PendingIntent.getBroadcast(
                context, reqCode, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private static int resolveBarColor(String barMode, int barPct, String accentHex) {
        if ("quota_remaining".equals(barMode)) {
            if (barPct <= 15) return Color.parseColor("#EF4444");
            if (barPct <= 40) return Color.parseColor("#F59E0B");
            return Color.parseColor("#10B981");
        }
        try {
            return Color.parseColor(accentHex);
        } catch (Exception e) {
            return Color.parseColor("#38BDF8");
        }
    }

    private static Bitmap makeProgressBitmap(int percent, int fillColor) {
        int w = 440;
        int h = 20;
        Bitmap bmp = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
        Canvas c = new Canvas(bmp);
        Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
        float r = h / 2f;

        p.setColor(Color.parseColor("#0D121D"));
        c.drawRoundRect(new RectF(0, 0, w, h), r, r, p);

        if (percent > 0) {
            float fw = Math.max(h, (w * percent) / 100f);
            p.setColor(fillColor);
            c.drawRoundRect(new RectF(0, 0, fw, h), r, r, p);
        }
        return bmp;
    }
}
