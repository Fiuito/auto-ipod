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
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap

/** Chamada pelo autoipod.py para baixar com o youtubedl-android. */
object Ponte {
    private lateinit var contexto: Context
    private var pronto = false
    private val ativos: MutableSet<String> = ConcurrentHashMap.newKeySet()

    @Volatile
    private var aviso = ""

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
        YoutubeDL.getInstance().init(contexto)
        FFmpeg.getInstance().init(contexto)
        pronto = true
    }

    /** O yt-dlp embutido envelhece rapido: atualiza a cada nova playlist. */
    private fun atualizar() {
        aviso = try {
            YoutubeDL.getInstance().updateYoutubeDL(contexto, YoutubeDL.UpdateChannel.STABLE)
            ""
        } catch (t: Throwable) {   // inclui Error, como ExceptionInInitializerError
            Log.w("autoipod", "Nao atualizou o yt-dlp", t)
            "Não foi possível atualizar o yt-dlp; usando a versão do APK. (${t.javaClass.simpleName}: ${t.message})"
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
        ativos.forEach { YoutubeDL.getInstance().destroyProcessById(it) }
    }

    @JvmStatic
    fun listar(url: String): String {
        iniciar()
        atualizar()
        val pedido = YoutubeDLRequest(url)
        pedido.addOption("--flat-playlist")
        pedido.addOption("--dump-single-json")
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
