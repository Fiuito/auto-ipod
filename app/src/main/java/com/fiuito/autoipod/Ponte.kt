package com.fiuito.autoipod

import android.content.Context
import android.net.Uri
import android.util.Log
import androidx.documentfile.provider.DocumentFile
import com.yausername.ffmpeg.FFmpeg
import com.yausername.youtubedl_android.YoutubeDL
import com.yausername.youtubedl_android.YoutubeDLException
import com.yausername.youtubedl_android.YoutubeDLRequest
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap

/** Chamada pelo autoipod.py para baixar com o youtubedl-android. */
object Ponte {
    private lateinit var contexto: Context
    private var pronto = false
    private val ativos: MutableSet<String> = ConcurrentHashMap.newKeySet()

    @Volatile
    private var aviso = ""
    @Volatile
    private var ultimaAtualizacao = 0L
    private val travaAtualizacao = Any()
    private val intervaloAtualizacaoOk = 30L * 60L * 1000L
    private val intervaloAtualizacaoErro = 10L * 60L * 1000L
    @Volatile
    private var ultimaAtualizacaoOk = false

    /**
     * Threads criadas pelo Python nao tem class loader, e o commons-io 2.5 (usado pela
     * biblioteca) quebra sem ele com ExceptionInInitializerError. Definir antes de qualquer chamada.
     */
    private fun prepararThread() {
        Thread.currentThread().contextClassLoader = contexto.classLoader
    }

    fun preparar(c: Context) {
        contexto = c.applicationContext
    }

    @Synchronized
    private fun iniciar() {
        prepararThread()
        if (pronto) return
        descartarYtdlpAntigo()
        YoutubeDL.getInstance().init(contexto)
        FFmpeg.getInstance().init(contexto)
        pronto = true
    }

    private fun arquivoYtdlp() = File(contexto.noBackupFilesDir, "youtubedl-android/yt-dlp/yt-dlp")

    /**
     * A biblioteca so copia o yt-dlp do APK se ainda nao houver um no aparelho. Depois de instalar
     * um APK novo, apaga a copia antiga (e a versao anotada) para valer a que veio nele.
     */
    private fun descartarYtdlpAntigo() {
        val instalado = contexto.packageManager.getPackageInfo(contexto.packageName, 0).lastUpdateTime
        val prefs = contexto.getSharedPreferences("autoipod", Context.MODE_PRIVATE)
        if (prefs.getLong("ytdlpDoApk", 0L) == instalado) return
        arquivoYtdlp().delete()
        contexto.getSharedPreferences("youtubedl-android", Context.MODE_PRIVATE).edit()
            .remove("dlpVersion").remove("dlpVersionName").commit()
        prefs.edit().putLong("ytdlpDoApk", instalado).apply()
    }

    /** Ultimo recurso: baixa direto da pagina de releases, sem a API do GitHub (que tem limite por IP). */
    private fun baixarYtdlpDireto() {
        val temp = File(contexto.cacheDir, "yt-dlp.novo")
        val conexao = URL("https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp")
            .openConnection() as HttpURLConnection
        try {
            conexao.connectTimeout = 10000
            conexao.readTimeout = 20000
            check(conexao.responseCode == 200) { "HTTP ${conexao.responseCode}" }
            conexao.inputStream.use { entrada -> temp.outputStream().use { entrada.copyTo(it) } }
            val inicio = temp.inputStream().use { byteArrayOf(it.read().toByte(), it.read().toByte()) }
            check(temp.length() > 1_000_000 && String(inicio) == "#!") { "arquivo incompleto" }
            temp.copyTo(arquivoYtdlp(), overwrite = true)
        } finally {
            temp.delete()
            conexao.disconnect()
        }
    }

    /** O yt-dlp embutido envelhece rapido: atualiza a cada nova playlist. */
    private fun atualizar(forcar: Boolean = true) {
        synchronized(travaAtualizacao) {
            val agora = System.currentTimeMillis()
            val intervalo = if (ultimaAtualizacaoOk) intervaloAtualizacaoOk else intervaloAtualizacaoErro
            if (!forcar && ultimaAtualizacao > 0L && (agora - ultimaAtualizacao) < intervalo) {
                return
            }
            val tentativas = listOf<Pair<String, () -> Unit>>(
                "STABLE" to { YoutubeDL.getInstance().updateYoutubeDL(contexto, YoutubeDL.UpdateChannel.STABLE); Unit },
                "NIGHTLY" to { YoutubeDL.getInstance().updateYoutubeDL(contexto, YoutubeDL.UpdateChannel.NIGHTLY); Unit },
                "download direto" to { baixarYtdlpDireto() }
            )
            var motivo = ""
            for ((nome, tentar) in tentativas) {
                try {
                    tentar()
                    aviso = ""
                    ultimaAtualizacao = System.currentTimeMillis()
                    ultimaAtualizacaoOk = true
                    return
                } catch (t: Throwable) {   // inclui Error, como ExceptionInInitializerError
                    Log.w("autoipod", "Nao atualizou o yt-dlp ($nome)", t)
                    motivo = "${t.javaClass.simpleName}: ${t.cause?.message ?: t.message}"
                }
            }
            ultimaAtualizacao = System.currentTimeMillis()
            ultimaAtualizacaoOk = false
            aviso = "Não foi possível atualizar o yt-dlp; usando a versão do APK. ($motivo)"
        }
    }

    private fun executar(pedido: YoutubeDLRequest): String {
        val id = UUID.randomUUID().toString()
        ativos.add(id)
        try {
            return YoutubeDL.getInstance().execute(pedido, id, null).out
        } finally {
            ativos.remove(id)
        }
    }

    @JvmStatic
    fun aviso(): String = aviso

    /** Copia o ZIP para a pasta escolhida pelo usuario (Storage Access Framework). */
    @JvmStatic
    fun salvarNaPasta(caminho: String, uri: String): String {
        prepararThread()
        val origem = File(caminho)
        val pasta = DocumentFile.fromTreeUri(contexto, Uri.parse(uri))
        check(pasta != null && pasta.canWrite()) { "sem acesso à pasta" }
        val antigo = pasta.findFile(origem.name)
        // grava primeiro e so depois apaga o ZIP anterior de mesmo nome
        val novo = checkNotNull(pasta.createFile("application/zip", origem.name)) { "não foi possível criar o arquivo" }
        try {
            checkNotNull(contexto.contentResolver.openOutputStream(novo.uri)) { "não foi possível gravar" }
                .use { saida -> origem.inputStream().use { it.copyTo(saida) } }
        } catch (t: Throwable) {
            novo.delete()
            throw t
        }
        if (antigo != null && antigo.delete()) novo.renameTo(origem.name)
        return novo.name ?: origem.name
    }

    /** Encerra os processos do yt-dlp em andamento. */
    @JvmStatic
    fun cancelar() {
        prepararThread()
        ativos.toList().forEach { id ->
            try {
                YoutubeDL.getInstance().destroyProcessById(id)
            } catch (t: Throwable) {
                Log.w("autoipod", "Falha ao encerrar processo $id", t)
            }
        }
    }

    @JvmStatic
    fun listar(url: String): String {
        iniciar()
        atualizar(forcar = true)
        return executarLista(url)
    }

    /** Busca rapida (ex.: ytsearch5:) sem repetir updateYoutubeDL em cada faixa do lote. */
    @JvmStatic
    fun buscar(url: String): String {
        iniciar()
        atualizar(forcar = false)
        return executarLista(url)
    }

    private fun executarLista(url: String): String {
        val pedido = YoutubeDLRequest(url)
        pedido.addOption("--flat-playlist")
        pedido.addOption("--no-warnings")
        pedido.addOption("--ignore-errors")
        pedido.addOption("--dump-single-json")
        pedido.addOption("--cache-dir", File(contexto.cacheDir, "yt-dlp").absolutePath)
        return executar(pedido)
    }

    @JvmStatic
    fun obter(url: String, pasta: String, baixar: Boolean): String {
        iniciar()
        if (!baixar) {
            val pedido = pedidoVideo(url)
            pedido.addOption("--skip-download")
            return executar(pedido)
        }
        return try {
            // AAC nativo do YouTube: nao precisa extrair nem converter
            executar(pedidoAudio(url, pasta, "bestaudio[ext=m4a]", converter = false))
        } catch (e: YoutubeDLException) {
            if (e.message?.contains("Requested format is not available") != true) throw e
            executar(pedidoAudio(url, pasta, "bestaudio/best", converter = true))
        }
    }

    private fun pedidoVideo(url: String): YoutubeDLRequest {
        val pedido = YoutubeDLRequest(url)
        pedido.addOption("--no-playlist")
        pedido.addOption("--no-warnings")
        pedido.addOption("--ignore-errors")
        pedido.addOption("--dump-single-json")
        // sem isto a biblioteca usa --no-cache-dir e o yt-dlp refaz trabalho em cada musica
        pedido.addOption("--cache-dir", File(contexto.cacheDir, "yt-dlp").absolutePath)
        return pedido
    }

    private fun pedidoAudio(url: String, pasta: String, formato: String, converter: Boolean): YoutubeDLRequest {
        val pedido = pedidoVideo(url)
        pedido.addOption("--no-simulate")
        pedido.addOption("--concurrent-fragments", "4")   // so tem efeito em formatos fragmentados
        pedido.addOption("-f", formato)
        if (converter) {
            pedido.addOption("-x")
            pedido.addOption("--audio-format", "m4a")
        }
        pedido.addOption("-o", "$pasta/%(id)s.%(ext)s")
        return pedido
    }
}
