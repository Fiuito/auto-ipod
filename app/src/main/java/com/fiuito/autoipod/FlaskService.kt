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
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.os.PowerManager
import android.os.Process
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import org.json.JSONObject
import kotlin.concurrent.thread
import kotlin.system.exitProcess

/** Mantem o servidor Flask vivo em primeiro plano. */
class FlaskService : Service() {
    private var servidor: Thread? = null
    private var trava: PowerManager.WakeLock? = null
    private var monitor: HandlerThread? = null
    private var ultimoEstado = ""
    private var baixando = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ENCERRAR) {
            ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
            stopSelf()
            Process.killProcess(Process.myPid())
            exitProcess(0)
        }
        val tipo = if (Build.VERSION.SDK_INT >= 29) ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC else 0
        ServiceCompat.startForeground(this, 1, notificacao("autoipod em execução", "Toque para abrir"), tipo)
        ultimoEstado = ""   // repinta a notificacao com o progresso atual
        if (servidor == null) iniciarServidor()
        return START_STICKY
    }

    private fun iniciarServidor() {
        // so e adquirida enquanto ha download, para poupar bateria
        trava = getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "autoipod:download")
            .apply { setReferenceCounted(false) }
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
        acompanhar()
    }

    /** Le o progresso do Python a cada 2 s e atualiza a notificacao. */
    private fun acompanhar() {
        val linha = HandlerThread("progresso").apply { start() }
        monitor = linha
        val relogio = Handler(linha.looper)
        relogio.postDelayed(object : Runnable {
            override fun run() {
                try {
                    atualizar()
                } catch (e: Exception) {
                    Log.w("autoipod", "Sem progresso", e)
                }
                relogio.postDelayed(this, 2000)
            }
        }, 2000)
    }

    private fun atualizar() {
        val json = Python.getInstance().getModule("autoipod").callAttr("progresso").toString()
        val p = JSONObject(json)
        val fase = p.getString("fase")
        val antes = baixando
        baixando = fase == "baixando"
        if (baixando) {
            trava?.let { if (!it.isHeld) it.acquire(6 * 60 * 60 * 1000L) }
        } else if (antes) {
            trava?.let { if (it.isHeld) it.release() }
        }
        if (json == ultimoEstado) return
        ultimoEstado = json

        val feitas = p.getInt("feitas")
        val total = p.getInt("total")
        val aviso = when (fase) {
            "baixando" -> notificacao(
                if (total > 0) "Baixando: $feitas de $total prontas" else "Preparando download",
                p.getString("msg"), feitas, total
            )
            "revisar" -> notificacao("Pronto para revisar", "$feitas músicas. Toque para abrir")
            "erro" -> notificacao("O download falhou", p.getString("msg"))
            "pronto" -> notificacao("ZIP salvo na pasta Download", "Toque para abrir")
            else -> notificacao("autoipod em execução", "Toque para abrir")
        }
        getSystemService(NotificationManager::class.java).notify(1, aviso)
    }

    private fun notificacao(titulo: String, texto: String, feitas: Int = -1, total: Int = 0): Notification {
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
            .setSmallIcon(if (feitas >= 0) android.R.drawable.stat_sys_download else R.drawable.ic_app)
            .setContentTitle(titulo)
            .setContentText(texto)
            .setOnlyAlertOnce(true)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .apply { if (feitas >= 0) setProgress(total, feitas, total == 0) }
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
        monitor?.quit()
        trava?.let { if (it.isHeld) it.release() }
        super.onDestroy()
    }

    companion object {
        private const val ENCERRAR = "com.fiuito.autoipod.ENCERRAR"
    }
}
