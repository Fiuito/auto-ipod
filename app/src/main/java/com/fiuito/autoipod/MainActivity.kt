package com.fiuito.autoipod

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.DocumentsContract
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat
import androidx.core.splashscreen.SplashScreen.Companion.installSplashScreen
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import kotlin.concurrent.thread

private const val SERVIDOR = "http://127.0.0.1:8000/"

class MainActivity : ComponentActivity() {
    private lateinit var web: WebView
    private var no_ar = false
    private var link: String? = null

    private var pedidoDeArquivo: ValueCallback<Array<Uri>>? = null

    private val seletorDePasta = registerForActivityResult(ActivityResultContracts.OpenDocumentTree()) { uri ->
        if (uri != null) guardarPasta(uri)
    }

    private val seletorDeImagem = registerForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        val callback = pedidoDeArquivo
        pedidoDeArquivo = null
        callback?.onReceiveValue(if (uri != null) arrayOf(uri) else null)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        val splash = installSplashScreen()
        super.onCreate(savedInstanceState)
        splash.setKeepOnScreenCondition { !no_ar }

        web = WebView(this)
        web.settings.javaScriptEnabled = true   // so paginas do proprio app (um player por vez)
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val url = request.url
                if (url.scheme == "autoipod") {
                    if (url.host == "escolher-pasta" && view.url?.startsWith(SERVIDOR) == true) {
                        seletorDePasta.launch(null)
                    }
                    return true
                }
                if (url.scheme == "http" || url.scheme == "https") {
                    if (url.host == "127.0.0.1" && url.port == 8000) return false
                    try {
                        startActivity(Intent(Intent.ACTION_VIEW, url))
                    } catch (e: Exception) {
                        Toast.makeText(this@MainActivity, "Não foi possível abrir o link externo.", Toast.LENGTH_SHORT).show()
                    }
                    return true
                }
                return true
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?
            ): Boolean {
                pedidoDeArquivo?.onReceiveValue(null)
                pedidoDeArquivo = filePathCallback
                return try {
                    seletorDeImagem.launch("image/*")
                    true
                } catch (e: Exception) {
                    pedidoDeArquivo?.onReceiveValue(null)
                    pedidoDeArquivo = null
                    Toast.makeText(this@MainActivity, "Não foi possível abrir a galeria.", Toast.LENGTH_SHORT).show()
                    true
                }
            }
        }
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

    override fun onStop() {
        super.onStop()
        web.evaluateJavascript("document.querySelectorAll('audio').forEach(function(a){a.pause()})", null)
    }

    override fun onDestroy() {
        pedidoDeArquivo?.onReceiveValue(null)
        pedidoDeArquivo = null
        super.onDestroy()
    }

    private fun guardarPasta(uri: Uri) {
        contentResolver.takePersistableUriPermission(
            uri, Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
        )
        // "primary:Music/iPod" -> caminho legivel
        val id = DocumentsContract.getTreeDocumentId(uri)
        val nome = if (id.startsWith("primary:")) "/storage/emulated/0/" + id.removePrefix("primary:") else id
        val corpo = "uri=" + URLEncoder.encode(uri.toString(), "UTF-8") + "&nome=" + URLEncoder.encode(nome, "UTF-8")
        thread {
            try {
                val c = URL("${SERVIDOR}pasta").openConnection() as HttpURLConnection
                c.requestMethod = "POST"
                c.instanceFollowRedirects = false
                c.doOutput = true
                c.setRequestProperty("Content-Type", "application/x-www-form-urlencoded")
                c.outputStream.use { it.write(corpo.toByteArray()) }
                c.responseCode
                c.disconnect()
                runOnUiThread { web.loadUrl("${SERVIDOR}config") }
            } catch (e: Exception) {
                runOnUiThread { Toast.makeText(this, "Não foi possível guardar a pasta.", Toast.LENGTH_LONG).show() }
            }
        }
    }

    /** Volta a tela inicial; se ja estiver nela (ou baixando), minimiza o app. */
    private fun voltar() {
        if (!no_ar) {
            moveTaskToBack(true)
            return
        }
        val atual = web.url ?: ""
        if (atual.startsWith("${SERVIDOR}config") || atual.startsWith("${SERVIDOR}album")) {
            web.loadUrl(SERVIDOR)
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
