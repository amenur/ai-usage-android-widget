package dev.amenur.aiusagewidget;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Bundle;
import android.util.TypedValue;
import android.view.Gravity;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

public class MainActivity extends Activity {
    private EditText urlInput;
    private TextView statusView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        int pad = dp(20);
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(Color.parseColor("#0B0D12"));

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(pad, dp(44), pad, pad);
        scroll.addView(root);

        TextView title = new TextView(this);
        title.setText("AI Usage Widget");
        title.setTextColor(Color.parseColor("#EEF2FF"));
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 22);
        title.setTypeface(null, android.graphics.Typeface.BOLD);
        root.addView(title);

        TextView sub = new TextView(this);
        sub.setText("Añade el widget «AI Usage · Todos los modelos» en tu pantalla de inicio. No hace falta abrir esta app para consultarlo.");
        sub.setTextColor(Color.parseColor("#8B95AD"));
        sub.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f);
        sub.setPadding(0, dp(6), 0, dp(20));
        root.addView(sub);

        TextView lbl = new TextView(this);
        lbl.setText("URL del servidor (Tailscale / LAN)");
        lbl.setTextColor(Color.parseColor("#CBD5E1"));
        lbl.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        lbl.setPadding(0, 0, 0, dp(6));
        root.addView(lbl);

        urlInput = new EditText(this);
        urlInput.setText(UsageStore.getServerUrl(this));
        urlInput.setTextColor(Color.parseColor("#F8FAFC"));
        urlInput.setHintTextColor(Color.parseColor("#64748B"));
        urlInput.setSingleLine(true);
        urlInput.setPadding(dp(12), dp(12), dp(12), dp(12));
        urlInput.setBackground(roundedBox("#131722", "#252C3F", 10));
        root.addView(urlInput);

        Button btnSave = makeButton("Guardar y actualizar widget", "#0284C7", "#FFFFFF");
        btnSave.setOnClickListener(v -> saveAndSync());
        LinearLayout.LayoutParams lpBtn = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        lpBtn.topMargin = dp(14);
        root.addView(btnSave, lpBtn);

        Button btnDash = makeButton("Abrir panel web en navegador ↗", "#191F2E", "#7DD3FC");
        btnDash.setOnClickListener(v -> {
            UsageStore.setServerUrl(this, urlInput.getText().toString());
            String url = UsageStore.getServerUrl(this) + "/?range=" + UsageStore.getSelectedRange(this);
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
        });
        LinearLayout.LayoutParams lpDash = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        lpDash.topMargin = dp(10);
        root.addView(btnDash, lpDash);

        statusView = new TextView(this);
        statusView.setTextColor(Color.parseColor("#94A3B8"));
        statusView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        statusView.setPadding(0, dp(16), 0, 0);
        root.addView(statusView);

        setContentView(scroll);
        saveAndSync();
    }

    private void saveAndSync() {
        String entered = urlInput.getText().toString();
        UsageStore.setServerUrl(this, entered);
        statusView.setText("Conectando con " + UsageStore.getServerUrl(this) + "…");
        new Thread(() -> {
            String range = UsageStore.getSelectedRange(getApplicationContext());
            UsageStore.FetchResult res = UsageStore.fetchAndCache(getApplicationContext(), range, true);
            UsageWidgetProvider.schedulePeriodicRefresh(getApplicationContext());
            UsageWidgetProvider.pushToAllWidgets(
                    getApplicationContext(), range, res.json, res.online, res.online ? null : "Caché (sin conexión)");
            runOnUiThread(() -> {
                if (res.online) {
                    statusView.setTextColor(Color.parseColor("#10B981"));
                    statusView.setText("Conectado correctamente. Widget actualizado.");
                } else {
                    statusView.setTextColor(Color.parseColor("#F59E0B"));
                    statusView.setText("No se pudo conectar (" + res.error + "). Comprueba Tailscale y que el servidor esté activo.");
                }
            });
        }).start();
    }

    private Button makeButton(String text, String bgHex, String fgHex) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setTextColor(Color.parseColor(fgHex));
        b.setGravity(Gravity.CENTER);
        b.setPadding(dp(14), dp(12), dp(14), dp(12));
        b.setBackground(roundedBox(bgHex, "#252C3F", 12));
        return b;
    }

    private GradientDrawable roundedBox(String bgHex, String strokeHex, int radiusDp) {
        GradientDrawable gd = new GradientDrawable();
        gd.setColor(Color.parseColor(bgHex));
        gd.setStroke(dp(1), Color.parseColor(strokeHex));
        gd.setCornerRadius(dp(radiusDp));
        return gd;
    }

    private int dp(int v) {
        return Math.round(TypedValue.applyDimension(
                TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics()));
    }
}
