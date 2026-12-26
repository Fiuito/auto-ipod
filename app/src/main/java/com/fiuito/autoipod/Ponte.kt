package com.fiuito.autoipod

import android.content.Context
import android.util.Log
import com.yausername.ffmpeg.FFmpeg
import com.yausername.youtubedl_android.YoutubeDL
import com.yausername.youtubedl_android.YoutubeDLRequest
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
        val pedido = YoutubeDLRequest(url)
        pedido.addOption("--no-playlist")
        pedido.addOption("--dump-single-json")
        if (baixar) {
            pedido.addOption("--no-simulate")
            pedido.addOption("-f", "bestaudio[ext=m4a]/bestaudio")
            pedido.addOption("-x")
            pedido.addOption("--audio-format", "m4a")
            pedido.addOption("-o", "$pasta/%(id)s.%(ext)s")
        } else {
            pedido.addOption("--skip-download")
        }
        return executar(pedido)
    }
}
