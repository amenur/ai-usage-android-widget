package dev.amenur.aiusagewidget;

import android.app.job.JobParameters;
import android.app.job.JobService;

public class RefreshJobService extends JobService {
    @Override
    public boolean onStartJob(final JobParameters params) {
        new Thread(() -> {
            try {
                String range = UsageStore.getSelectedRange(getApplicationContext());
                UsageWidgetProvider.fetchAndRenderSync(getApplicationContext(), range, false);
            } finally {
                jobFinished(params, false);
            }
        }).start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        return true;
    }
}
