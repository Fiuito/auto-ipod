package com.fiuito.autoipod

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Environment
import android.os.IBinder
import android.os.PowerManager
import android.os.Process
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import kotlin.concurrent.thread
import kotlin.system.exitProcess

/** Mantem o servidor Flask vivo em primeiro plano. */
class FlaskService : Service() {
    private var servidor: Thread? = null
    private var trava: PowerManager.WakeLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ENCERRAR) {
            ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
            stopSelf()
            Process.killProcess(Process.myPid())
            exitProcess(0)
        }
        val tipo = if (Build.VERSION.SDK_INT >= 29) ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC else 0
        ServiceCompat.startForeground(this, 1, notificacao(), tipo)
        if (servidor == null) iniciarServidor()
        return START_STICKY
    }

    private fun iniciarServidor() {
        trava = getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "autoipod:download")
            .apply { acquire(6 * 60 * 60 * 1000L) }
        Ponte.preparar(this)
        if (!Python.isStarted()) Python.start(AndroidPlatform(applicationContext))
        val download = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
        servidor = thread(name = "flask") {
            try {
                Python.getInstance().getModule("autoipod")
                    .callAttr("servir", filesDir.absolutePath, download.absolutePath)
            } catch (e: Exception) {
                Log.e("autoipod", "Servidor parou", e)
            }
        }
    }

    private fun notificacao(): Notification {
        if (Build.VERSION.SDK_INT >= 26) {
            getSystemService(NotificationManager::class.java).createNotificationChannel(
                NotificationChannel("servidor", "autoipod", NotificationManager.IMPORTANCE_LOW)
            )
        }
        val abrir = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE
        )
        val encerrar = PendingIntent.getService(
            this, 1, Intent(this, FlaskService::class.java).setAction(ENCERRAR), PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, "servidor")
            .setSmallIcon(R.drawable.ic_app)
            .setContentTitle("autoipod em execução")
            .setContentText("Toque para abrir")
            .setContentIntent(abrir)
            .addAction(0, "Encerrar", encerrar)
            .setOngoing(true)
            .build()
    }

    /** Android 15+ limita servicos dataSync a 6 h por dia. */
    override fun onTimeout(startId: Int, fgsType: Int) {
        stopSelf()
    }

    override fun onDestroy() {
        trava?.let { if (it.isHeld) it.release() }
        super.onDestroy()
    }

    companion object {
        private const val ENCERRAR = "com.fiuito.autoipod.ENCERRAR"
    }
}
