package com.fiuito.autoipod

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.core.content.ContextCompat
import androidx.core.splashscreen.SplashScreen.Companion.installSplashScreen
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

private const val SERVIDOR = "http://127.0.0.1:8000/"

class MainActivity : ComponentActivity() {
    private lateinit var web: WebView
    private var no_ar = false
    private var link: String? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        val splash = installSplashScreen()
        super.onCreate(savedInstanceState)
        splash.setKeepOnScreenCondition { !no_ar }

        web = WebView(this)
        web.webViewClient = WebViewClient()
        setContentView(web)
        // nao deixa a pagina ficar embaixo das barras do sistema nem do teclado
        ViewCompat.setOnApplyWindowInsetsListener(web.parent as android.view.View) { v, insets ->
            val b = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            v.setPadding(b.left, b.top, b.right, b.bottom)
            WindowInsetsCompat.CONSUMED
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() = voltar()
        })

        link = linkCompartilhado(intent)
        pedirPermissoes()
        ContextCompat.startForegroundService(this, Intent(this, FlaskService::class.java))
        esperarServidor()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        link = linkCompartilhado(intent)
        ContextCompat.startForegroundService(this, Intent(this, FlaskService::class.java))
        if (no_ar) abrir()
    }

    /** Volta a tela inicial; se ja estiver nela (ou baixando), minimiza o app. */
    private fun voltar() {
        if (!no_ar) {
            moveTaskToBack(true)
            return
        }
        thread {
            val voltou = try {
                val c = URL("${SERVIDOR}voltar?app=1").openConnection() as HttpURLConnection
                c.requestMethod = "POST"
                c.connectTimeout = 2000
                c.readTimeout = 2000
                val r = c.inputStream.bufferedReader().use { it.readText() }
                c.disconnect()
                r == "voltou"
            } catch (e: Exception) {
                false
            }
            runOnUiThread { if (voltou) web.loadUrl(SERVIDOR) else moveTaskToBack(true) }
        }
    }

    private fun linkCompartilhado(i: Intent): String? {
        if (i.action != Intent.ACTION_SEND) return null
        val texto = i.getStringExtra(Intent.EXTRA_TEXT) ?: return null
        return Regex("""https?://\S*(youtube\.com|youtu\.be)/\S+""").find(texto)?.value
    }

    private fun abrir() {
        val l = link
        web.loadUrl(if (l == null) SERVIDOR else "$SERVIDOR?url=${Uri.encode(l)}")
        link = null
    }

    private fun esperarServidor() {
        thread {
            var respondeu = false
            var tentativas = 0
            while (!respondeu && tentativas++ < 120 && !isDestroyed) {
                try {
                    val c = URL(SERVIDOR).openConnection() as HttpURLConnection
                    c.connectTimeout = 1000
                    c.readTimeout = 2000
                    respondeu = c.responseCode == 200
                    c.disconnect()
                } catch (e: Exception) {
                    Thread.sleep(500)
                }
            }
            runOnUiThread {
                no_ar = true
                if (respondeu) abrir()
                else Toast.makeText(this, "O servidor não iniciou. Feche e abra o app.", Toast.LENGTH_LONG).show()
            }
        }
    }

    private fun pedirPermissoes() {
        val p = when {
            Build.VERSION.SDK_INT >= 33 -> Manifest.permission.POST_NOTIFICATIONS
            Build.VERSION.SDK_INT <= 29 -> Manifest.permission.WRITE_EXTERNAL_STORAGE
            else -> return
        }
        if (checkSelfPermission(p) != PackageManager.PERMISSION_GRANTED) requestPermissions(arrayOf(p), 1)
    }
}
