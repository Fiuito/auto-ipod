#!/usr/bin/env python3
"""autoipod: playlist do YouTube -> ZIP de M4A com tags e capas, para iPod/iTunes."""
import io, json, os, re, shutil, tempfile, threading, time, zipfile
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlparse

import requests
from flask import Flask, abort, redirect, render_template_string, request, send_file
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image

try:  # dentro do APK (Chaquopy) o download e feito pelo youtubedl-android
    from java import jclass
    Ponte = jclass("com.fiuito.autoipod.Ponte")
except ImportError:  # Termux / PC
    Ponte = None
    import yt_dlp

BASE = Path(__file__).resolve().parent
TRABALHO = BASE / "trabalho"
SAIDA = Path.home() / "storage" / "downloads"
if not SAIDA.exists():
    SAIDA = BASE / "saida"
UA = {"User-Agent": "autoipod/1.0 (https://github.com/Fiuito/auto-ipod)"}

app = Flask(__name__)
estado = {"fase": "parado", "msg": "", "pasta": None, "faixas": [], "nome": "", "falhas": [], "zip": "", "aviso": "", "total": 0, "duracao": ""}
trava = threading.Lock()
cancelamento = threading.Event()  # um por download
trava_ritmo = threading.Lock()
proximo, penalidade = {}, {}  # controle de ritmo por servico, entre threads
VERSAO = 5
ESTRUTURAS = {"artista_album": "Artista/Álbum/01 - Título.m4a", "artista": "Artista/01 - Título.m4a",
              "tudo_junto": "01 - Artista - Título.m4a"}
PADRAO = {"simultaneos": 3, "estrutura": "artista_album", "relatorio": True, "uri": "", "pasta_nome": ""}


def arquivo_config():
    return TRABALHO.parent / "config.json"


def ler_config():
    cfg = dict(PADRAO)
    try:
        salvo = json.loads(arquivo_config().read_text(encoding="utf-8"))
        cfg.update({k: salvo[k] for k in PADRAO if k in salvo})
    except (OSError, ValueError, TypeError):
        pass
    try:
        cfg["simultaneos"] = min(5, max(2, int(cfg["simultaneos"])))
    except (ValueError, TypeError):
        cfg["simultaneos"] = 3
    if cfg["estrutura"] not in ESTRUTURAS:
        cfg["estrutura"] = "artista_album"
    return cfg


def salvar_config(**mudancas):
    cfg = {**ler_config(), **mudancas}
    destino = arquivo_config()
    destino.parent.mkdir(parents=True, exist_ok=True)
    temp = destino.with_suffix(".tmp")
    temp.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, destino)


def limpar_nome(s, padrao="Desconhecido"):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(s or "")).strip(" .")
    return s[:80].strip(" .") or padrao


def limpar_titulo(t):
    lixo = r"official|oficial|video|v[ií]deo|clipe|lyrics?|letra|legendado|tradu[cç][aã]o|audio|[aá]udio|visuali[sz]er|remaster(?:ed)?|\bhd\b|\b4k\b|\bmv\b"
    t = re.sub(r"[\(\[\{][^\)\]\}]*(?:%s)[^\)\]\}]*[\)\]\}]" % lixo, "", t or "", flags=re.I)
    ano = r"[\(\[\{](?![^\)\]\}]*\b(?:live|ao vivo|acoustic|ac[uú]stico|remix)\b)[^\)\]\}]*\b(?:19|20)\d\d\b[^\)\]\}]*[\)\]\}]"
    t = re.sub(ano, "", t, flags=re.I)
    t = re.sub(r"\|.*(?:%s).*$" % lixo, "", t, flags=re.I)
    fim = r"(?:\+\s*(?:lyrics?|letra)|w/\s*lyrics?|with lyrics|lyrics|(?:official|oficial)(?:\s+music)?(?:\s+(?:video|audio))?|music video|\bhd|\b4k)"
    for _ in range(3):
        t = re.sub(r"\s*[-+|]?\s*%s\s*$" % fim, "", t.strip(), flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" -–—|+")


def candidatos(info):
    """Possiveis pares (titulo, artista), do mais provavel ao menos. A base de musicas diz qual esta certo."""
    canal = re.sub(r"\s*-\s*Topic$|VEVO$|\s+Official$|\s+Oficial$", "", info.get("uploader") or info.get("channel") or "", flags=re.I).strip()
    pares = []
    if info.get("track") and (info.get("artists") or info.get("artist")):
        pares.append((info["track"], (info.get("artists") or [info["artist"].split(",")[0]])[0]))
    titulo = limpar_titulo(info.get("title"))
    por = re.split(r"\s*[-–—]\s*by\s+|\s+by\s+", titulo, maxsplit=1, flags=re.I)
    partes = re.split(r"\s+[-–—|]\s+", titulo)
    if len(partes) >= 3 and parecido(partes[0], canal) >= 0.75:  # "Canal - Artista - Musica"
        partes = partes[1:]
        pares.append((partes[1], partes[0]))
    if len(partes) >= 2:
        x, y = partes[0], partes[1]
        inverso = parecido(y, canal) > parecido(x, canal)
        pares += [(x, y), (y, x)] if inverso else [(y, x), (x, y)]
    if len(por) == 2:
        pares.insert(len(pares) if len(partes) >= 2 else 0, (por[0], por[1]))
    pares.append((titulo, canal))
    vistos, saida = set(), []
    for t, a in pares:
        t, a = t.strip(), a.strip()
        if t and (t.lower(), a.lower()) not in vistos:
            vistos.add((t.lower(), a.lower()))
            saida.append((t, a))
    return saida[:5]


def parecido(a, b):
    n = lambda s: re.sub(r"\W+", "", (s or "").lower())
    a, b = n(a), n(b)
    if not a or not b:
        return 0
    if a == b or (min(len(a), len(b)) >= 6 and (a.startswith(b) or b.startswith(a))):
        return 1
    return SequenceMatcher(None, a, b).ratio()


VERSOES = r"\b(?:remix|mix|live|ao vivo|acoustic|ac[uú]stico|instrumental|demo|reprise|version|vers[aã]o|edit|part|pt|parte)\b"


def sem_extras(t):
    """Tira feat./remaster e subtitulo de trilha no FIM do titulo; mantem variacoes de audio."""
    t = re.sub(r"\s*[\(\[](?:feat|ft|with|remaster|\d{4})[^\)\]]*[\)\]]", "", t or "", flags=re.I)
    t = re.sub(r"\s+-\s+(?:\d{4}\s+)?remaster.*$", "", t, flags=re.I)
    m = re.search(r"(?<=\S)\s+[\(\[]([^\(\)\[\]]*)[\)\]]\s*$", t)
    if m and not re.search(VERSOES, m.group(1), re.I):
        t = t[:m.start()]
    return t.strip()


COLETANEA = re.compile(r"highlights|greatest|best of|\bhits\b|collection|essential|anthology|soundtrack|trilha|karaoke|tribute|"
                       r"\bnow that\b|stereo mixes|box set|the complete|\bgold\b|\bplatinum\b|retrospective", re.I)


def homonimo(album, artista):
    """Album com o nome do artista: pode ser estreia (David Bowie) ou coletanea (Nirvana)."""
    limpo = re.sub(r"\s*[\(\[].*?[\)\]]", "", album or "")
    return limpo.strip().lower() == (artista or "").strip().lower()


TIPOS = {"live": r"\b(?:live|ao vivo)\b", "acustico": r"\b(?:acoustic|ac[uú]stico|unplugged)\b", "remix": r"\bremix\b"}


def tipos(texto):
    return {nome for nome, rx in TIPOS.items() if re.search(rx, texto or "", re.I)}


def pedida(titulo):
    """Versao que o titulo pede: so olha parenteses e sufixo, para nao confundir 'Live and Let Die'."""
    return tipos(" ".join(re.findall(r"[\(\[]([^\)\]]*)[\)\]]", titulo) + re.findall(r"\s-\s(.+)$", titulo)))


def base(t):
    t = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", t or "")
    return re.sub(r"\s+-\s+.*\b(?:live|ao vivo|acoustic|ac[uú]stico|remix|unplugged)\b.*$", "", t, flags=re.I).strip() or t


def norm(t):
    return re.sub(r"\W+", "", (t or "").lower())


def confere(titulo, artista, nome, nome_art):
    """(aceita, tem_certeza). Sem artista (busca livre), so ha certeza se os dois aparecem no titulo."""
    if pedida(titulo) or dica_dvd(titulo):
        titulo, nome = base(titulo), base(nome)
    else:
        nome = sem_extras(nome)
    if artista:
        return parecido(titulo, nome) >= 0.85 and parecido(artista, nome_art) >= 0.8, True
    q = norm(titulo)
    if len(norm(nome)) >= 4 and len(norm(nome_art)) >= 4 and norm(nome) in q and norm(nome_art) in q:
        return True, True
    return parecido(titulo, nome) >= 0.9, False


def reservar(chave, intervalo):
    """Espera a vez de chamar o servico; funciona com varias threads."""
    with trava_ritmo:
        agora = time.time()
        vez = max(agora, proximo.get(chave, 0))
        proximo[chave] = vez + max(intervalo, penalidade.get(chave, 0))
    if vez > agora:
        time.sleep(vez - agora)


def dica_dvd(titulo):
    """Texto de '(DVD Nome do Show)' no fim do titulo, normalizado."""
    m = re.search(r"[\(\[]([^\)\]]*\bdvd\b[^\)\]]*)[\)\]]", titulo, re.I)
    return norm(m.group(1)) if m else ""


def pedir(url, params, intervalo, chave, log):
    for tentativa in range(3):
        reservar(chave, intervalo)
        try:
            r = requests.get(url, params=params, headers=UA, timeout=20)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            log.append("%s falhou: %s" % (chave, str(e)[:150]))
            codigo = getattr(getattr(e, "response", None), "status_code", None)
            ocupado = codigo in (403, 429, 503)
            with trava_ritmo:
                if codigo in (403, 429):  # bloqueou por excesso: desacelera o resto da playlist
                    penalidade[chave] = 3.2
                espera = 1.5 if ocupado else 3 * (tentativa + 1)
                proximo[chave] = max(proximo.get(chave, 0), time.time() + espera)
            if ocupado and tentativa >= 1:
                break
    return {}


def buscar_itunes(titulo, artista, duracao, log):
    quer, dica = pedida(titulo), dica_dvd(titulo)
    for pais in ("BR", "US"):
        dados = pedir("https://itunes.apple.com/search",
                      {"term": " ".join([artista, base(titulo) if quer or dica else titulo] + (["live"] if "live" in quer else [])).strip(), "entity": "song", "limit": 50, "country": pais}, 1.2, "iTunes", log)
        opcoes = []
        for g in dados.get("results", []):
            aceita, firme = confere(titulo, artista, g.get("trackName"), g.get("artistName"))
            tem = tipos("%s %s" % (g.get("trackName"), g.get("collectionName")))
            if not aceita or not quer <= tem:
                continue
            album = g.get("collectionName") or ""
            coletanea = bool(COLETANEA.search(album)) or g.get("collectionArtistName") == "Various Artists"
            mesmo_nome = homonimo(album, g.get("artistName"))
            single = bool(re.search(r" - (Single|EP)$", album))
            versao = bool((tem - quer) & {"live", "remix"}) or bool(re.search(r"\binstrumentals?\b", "%s %s" % (g.get("trackName"), album), re.I))
            dif = abs(g["trackTimeMillis"] / 1000 - duracao) if g.get("trackTimeMillis") and duracao else 30
            data = (g.get("releaseDate") or "9999")[:10]
            extra = bool(re.search(r"deluxe|expanded|anniversary|edition", album, re.I))
            no_dvd = len(norm(album)) if dica and norm(album) and norm(album) in dica else 0
            ordem = (-no_dvd, coletanea, versao, single, mesmo_nome, dif >= 10, data[:4], extra, data)
            arte = (g.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
            opcoes.append((ordem, {"titulo": sem_extras(g["trackName"]), "artista": g["artistName"],
                                   "album": re.sub(r" - (Single|EP)$", "", album), "ano": data[:4] if data != "9999" else "",
                                   "faixa": str(g.get("trackNumber") or ""), "capas": [arte] if arte else [],
                                   "certo": firme and not (coletanea or versao or mesmo_nome), "coletanea": coletanea}))
        if opcoes:
            return min(opcoes, key=lambda o: o[0])[1]
    return None


def numero_da_faixa(release, titulo, log):
    dados = pedir("https://musicbrainz.org/ws/2/release/%s" % release, {"inc": "recordings", "fmt": "json"}, 1.1, "MusicBrainz", log)
    for disco in dados.get("media", []):
        for t in disco.get("tracks", []):
            if parecido(titulo, sem_extras(t.get("title"))) > 0.9:
                return str(t.get("position") or "")
    return ""


def buscar_mb(titulo, artista, duracao, log):
    aspas = lambda s: '"' + s.replace("\\", " ").replace('"', " ") + '"'
    quer = pedida(titulo)
    q = "recording:%s AND status:official" % aspas(base(titulo) if quer or dica_dvd(titulo) else titulo)
    if artista:
        q += " AND artist:%s" % aspas(artista)
    dados = pedir("https://musicbrainz.org/ws/2/recording", {"query": q, "fmt": "json", "limit": 100}, 1.1, "MusicBrainz", log)
    opcoes = []
    for g in dados.get("recordings", []):
        nome_art = "".join(c.get("name", "") + c.get("joinphrase", "") for c in g.get("artist-credit", []))
        aceita, firme = confere(titulo, artista, g.get("title"), nome_art)
        if g.get("score", 0) < 80 or not aceita:
            continue
        dif = abs(g["length"] / 1000 - duracao) if g.get("length") and duracao else 30
        for rel in g.get("releases", []):
            grupo = rel.get("release-group", {})
            album = rel.get("title", "")
            secundarios = list(grupo.get("secondary-types") or [])
            tem = tipos(" ".join([g.get("title", ""), g.get("disambiguation", ""), album] + secundarios))
            if not quer <= tem:
                continue
            if "live" in quer:
                secundarios = [x for x in secundarios if x != "Live"]
            coletanea = bool(secundarios) or bool(COLETANEA.search(album)) or bool(re.search(r"\binstrumentals?\b", album, re.I))
            data = rel.get("date") or "9999"
            midias = rel.get("media") or []
            faixa = midias[0]["track"][0].get("number", "") if midias and midias[0].get("track") else ""
            ordem = (coletanea, rel.get("status") != "Official", grupo.get("primary-type") != "Album", homonimo(album, nome_art), data[:4], dif >= 10, data)
            opcoes.append((ordem, {"titulo": g["title"], "artista": nome_art, "album": album,
                                   "ano": data[:4] if data != "9999" else "", "faixa": faixa if str(faixa).isdigit() else "",
                                   "release": rel.get("id"),
                                   "capas": ["https://coverartarchive.org/release/%s/front-500" % rel.get("id"),
                                             "https://coverartarchive.org/release-group/%s/front-500" % grupo.get("id")],
                                   "certo": firme and not (coletanea or homonimo(album, nome_art)) and dif < 10, "coletanea": coletanea}))
    if not opcoes:
        return None
    r = min(opcoes, key=lambda o: o[0])[1]
    if not r["faixa"]:
        r["faixa"] = numero_da_faixa(r["release"], titulo, log)
    return r


def sem_separador(info):
    """'Artista Musica' sem hifen: tenta as 1 a 3 primeiras palavras como artista e, por fim, busca livre."""
    titulo = limpar_titulo(info.get("title"))
    if info.get("track") or re.search(r"\s[-–—|]\s|\bby\s", titulo, re.I):
        return []
    palavras = titulo.split()
    pares = [(" ".join(palavras[n:]), " ".join(palavras[:n])) for n in (3, 2, 1)
             if len(palavras) > n and not palavras[n].startswith(("(", "["))]
    return pares + [(titulo, "")]


def identificar(info, log):
    pares, dur = candidatos(info), info.get("duration")
    reserva = None
    for busca in (buscar_itunes, buscar_mb):
        for titulo, artista in pares:
            r = busca(titulo, artista, dur, log)
            if r and not r["coletanea"]:
                return r, pares[0]
            reserva = reserva or r
    for busca in (buscar_itunes, buscar_mb):
        for titulo, artista in sem_separador(info):
            r = busca(titulo, artista, dur, log)
            if r and not r["coletanea"]:
                return r, pares[0]
            reserva = reserva or r
    return reserva, pares[0]


def salvar_jpeg(dados, destino):
    img = Image.open(io.BytesIO(dados)).convert("RGB")
    lado = min(img.size)
    x, y = (img.width - lado) // 2, (img.height - lado) // 2
    img = img.crop((x, y, x + lado, y + lado)).resize((500, 500))
    img.save(destino, "JPEG", quality=90, progressive=False)


def baixar_capa(urls, destino):
    for url in urls:
        try:
            r = requests.get(url, headers=UA, timeout=30)
            r.raise_for_status()
            salvar_jpeg(r.content, destino)
            return True
        except Exception:
            continue
    return False


def opcoes_ydl(**extra):
    return {"quiet": True, "no_warnings": True, "noprogress": True, "js_runtimes": {"node": {}}, **extra}


def ler_json(saida):
    """A ultima linha que comeca com { e o JSON; avisos podem vir antes."""
    linhas = [x for x in str(saida).splitlines() if x.startswith("{")]
    if not linhas:
        raise RuntimeError("o yt-dlp nao devolveu dados (video indisponivel?)")
    return json.loads(linhas[-1])


def resumo_erro(e):
    """Mostra as linhas de ERRO, e nao o primeiro aviso da saida."""
    texto = str(e).strip()
    erros = " ".join(x for x in texto.splitlines() if x.startswith("ERROR"))
    return erros[:400] or texto[-400:]


def listar_playlist(url):
    if Ponte:
        return ler_json(Ponte.listar(url))
    with yt_dlp.YoutubeDL(opcoes_ydl(extract_flat="in_playlist")) as y:
        return y.extract_info(url, download=False)


def obter_video(vid, pasta, baixar):
    url = "https://www.youtube.com/watch?v=" + vid
    if Ponte:
        return ler_json(Ponte.obter(url, str(pasta), baixar))
    ydl = opcoes_ydl(format="bestaudio[ext=m4a]/bestaudio", noplaylist=True,
                     outtmpl=str(pasta / "%(id)s.%(ext)s"),
                     postprocessors=[{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}])
    with yt_dlp.YoutubeDL(ydl) as y:
        return y.extract_info(url, download=baixar)


def marcar(cancelado, **mudancas):
    """So altera a tela se este download nao foi cancelado."""
    with trava:
        if not cancelado.is_set():
            estado.update(**mudancas)


def baixar_audio(vid, pasta, audio, cancelado):
    """Baixa numa pasta temporaria: um cancelamento nunca deixa M4A pela metade no cache."""
    temp = Path(tempfile.mkdtemp(prefix="tmp-", dir=pasta))
    try:
        info = obter_video(vid, temp, True)
        if not cancelado.is_set() and (temp / audio.name).exists():
            os.replace(temp / audio.name, audio)
        return info
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def publicar(cancelado, prontas, i, f):
    """Mostra a faixa concluida, mantendo a ordem da playlist."""
    with trava:
        if not cancelado.is_set():
            prontas[i] = f
            estado["faixas"] = [prontas[k] for k in sorted(prontas)]


def montar_ficha(vid, info, pasta, cancelado, prontas, i, tempo_audio):
    """Identifica a musica e baixa a capa. Roda em paralelo com o proximo download."""
    if cancelado.is_set():
        return
    inicio, log = time.time(), []
    achado, titulo, artista = None, info.get("title") or vid, info.get("uploader") or ""
    try:
        achado, (titulo, artista) = identificar(info, log)
    except Exception as e:
        log.append("identificacao falhou: %s" % str(e)[:150])
    f = {"id": vid, "v": VERSAO, "titulo": titulo, "artista": artista, "album": info.get("album") or "", "faixa": "",
         "ano": str(info.get("release_year") or ""), "certo": False, "capa": False,
         "original": info.get("title") or "", "canal": info.get("uploader") or "", "log": log}
    capas = []
    if achado:
        f.update({k: achado[k] for k in ("titulo", "artista", "album", "ano", "faixa", "certo")})
        capas = achado["capas"]
    f["album"] = f["album"] or "Desconhecido"
    try:
        f["capa"] = baixar_capa(capas + [info.get("thumbnail") or "", "https://i.ytimg.com/vi/%s/hqdefault.jpg" % vid], pasta / (vid + ".jpg"))
        if not achado and any("falhou" in x for x in log):
            f["v"] = 0   # tenta identificar de novo na proxima vez
        f["tempo"] = {"audio_s": round(tempo_audio, 1), "busca_s": round(time.time() - inicio, 1)}
        (pasta / (vid + ".json")).write_text(json.dumps(f))
    except Exception as e:
        log.append("capa/ficha falhou: %s" % str(e)[:150])
    publicar(cancelado, prontas, i, f)


def reaproveitar(salva):
    """Fichas da v6 marcadas como certas continuam valendo (evita consultar o YouTube de novo)."""
    if salva.get("v") == VERSAO:
        return True
    return salva.get("v") == 4 and salva.get("certo") and "instrumental" not in salva.get("album", "").lower()


def baixar_faixa(i, item, total, pasta, cancelado, prontas, falhas, buscas, tarefas):
    """Roda em uma das threads de download; a identificacao segue em outra fila."""
    if cancelado.is_set():
        return
    vid = item["id"]
    ficha, audio = pasta / (vid + ".json"), pasta / (vid + ".m4a")
    if ficha.exists() and audio.exists():  # ja baixada: retoma de onde parou
        salva = json.loads(ficha.read_text())
        if reaproveitar(salva):
            publicar(cancelado, prontas, i, salva)
            return
    marcar(cancelado, msg="Baixando: %s" % (item.get("title") or vid))
    info, erro, inicio = None, "", time.time()
    for tentativa in range(3):
        if cancelado.is_set():
            return
        try:
            if audio.exists():
                info = obter_video(vid, pasta, False)
            else:
                info = baixar_audio(vid, pasta, audio, cancelado)
            if audio.exists():
                break
            info, erro = None, "o arquivo M4A nao foi criado"
        except Exception as e:
            erro = resumo_erro(e)
        if cancelado.wait(3 * (tentativa + 1)):
            return
    if cancelado.is_set():
        return
    if not info:
        falhas.append("%s: %s" % (item.get("title") or vid, erro))
        return
    tarefas.append(buscas.submit(montar_ficha, vid, info, pasta, cancelado, prontas, i, time.time() - inicio))


def esperar(tarefas, cancelado):
    """Espera as tarefas; devolve False se o usuario cancelar."""
    while not all(t.done() for t in tarefas):
        if cancelado.wait(0.5):
            return False
    for t in tarefas:
        t.result()
    return not cancelado.is_set()


def processar(url, cancelado):
    prontas, falhas, tarefas, comeco = {}, [], [], time.time()
    cfg = ler_config()
    downloads = ThreadPoolExecutor(max_workers=cfg["simultaneos"])
    buscas = ThreadPoolExecutor(max_workers=2)
    try:
        marcar(cancelado, msg="Lendo a playlist...", faixas=[], falhas=falhas, zip="", aviso="", total=0, duracao="")
        penalidade.clear()
        pl = listar_playlist(url)
        if cancelado.is_set():
            return
        if Ponte:
            marcar(cancelado, aviso=str(Ponte.aviso()))
        vistos, itens = set(), []
        for e in pl.get("entries") or [pl]:  # video repetido na playlist entra uma vez
            if e and e.get("id") and e["id"] not in vistos:
                vistos.add(e["id"])
                itens.append(e)
        if not itens:
            raise RuntimeError("Nenhum video encontrado. A playlist e privada?")
        pasta = TRABALHO / limpar_nome(pl.get("id"))
        pasta.mkdir(parents=True, exist_ok=True)
        marcar(cancelado, pasta=pasta, nome=pl.get("title") or "Playlist", total=len(itens))
        baixando = [downloads.submit(baixar_faixa, i, item, len(itens), pasta, cancelado, prontas, falhas, buscas, tarefas)
                    for i, item in enumerate(itens, 1)]
        if not esperar(baixando, cancelado):
            return
        marcar(cancelado, msg="Terminando de buscar capas e dados...")
        if not esperar(tarefas, cancelado):
            return
        faixas = [prontas[k] for k in sorted(prontas)]
        if cfg["relatorio"]:
            try:
                SAIDA.mkdir(parents=True, exist_ok=True)
                (SAIDA / "autoipod-relatorio.txt").write_text(json.dumps(faixas, ensure_ascii=False, indent=1), encoding="utf-8")
            except OSError as e:
                print("Relatorio nao salvo:", e)
        minutos, segundos = divmod(int(time.time() - comeco), 60)
        marcar(cancelado, fase="revisar", msg="", duracao="%d min %02d s" % (minutos, segundos))
    except Exception as e:
        marcar(cancelado, fase="erro", msg=resumo_erro(e))
    finally:
        downloads.shutdown(wait=False, cancel_futures=True)
        buscas.shutdown(wait=False, cancel_futures=True)


def progresso():
    """Lido pelo FlaskService para atualizar a notificacao."""
    with trava:
        return json.dumps({"fase": estado["fase"], "msg": estado["msg"], "total": estado["total"],
                           "feitas": len(estado["faixas"]) + len(estado["falhas"])})


def destino_livre(pasta, nome):
    pasta.mkdir(parents=True, exist_ok=True)
    destino, n = pasta / (nome + ".zip"), 2
    while destino.exists() and not os.access(destino, os.W_OK):  # arquivo de uma instalacao anterior
        destino, n = pasta / ("%s (%d).zip" % (nome, n)), n + 1
    return destino


def caminho_no_zip(f, num, estrutura):
    artista, titulo = limpar_nome(f["artista"]), limpar_nome(f["titulo"])
    prefixo = "%02d - " % num if num else ""
    if estrutura == "tudo_junto":
        return "%s%s - %s" % (prefixo, artista, titulo)
    if estrutura == "artista":
        return "%s/%s%s" % (artista, prefixo, titulo)
    return "%s/%s/%s%s" % (artista, limpar_nome(f["album"]), prefixo, titulo)


def gerar_zip(pasta, nome, faixas, estrutura="artista_album", saida=None):
    destino = destino_livre(saida or SAIDA, "autoipod - %s" % limpar_nome(nome))
    usados, lista = set(), ["#EXTM3U"]
    with zipfile.ZipFile(destino, "w", zipfile.ZIP_STORED) as z:
        for f in faixas:
            audio, capa = pasta / (f["id"] + ".m4a"), pasta / (f["id"] + ".jpg")
            m = MP4(audio)
            if m.tags is None:
                m.add_tags()
            m["\xa9nam"], m["\xa9ART"], m["\xa9alb"] = f["titulo"], f["artista"], f["album"]
            m["aART"] = f["artista"]
            num = int(f["faixa"]) if str(f["faixa"]).isdigit() else 0
            if num:
                m["trkn"] = [(num, 0)]
            if f["ano"]:
                m["\xa9day"] = f["ano"]
            if capa.exists():
                m["covr"] = [MP4Cover(capa.read_bytes(), imageformat=MP4Cover.FORMAT_JPEG)]
            m.save()
            base = caminho_no_zip(f, num, estrutura)
            caminho, n = base + ".m4a", 2
            while caminho.lower() in usados:
                caminho, n = "%s (%d).m4a" % (base, n), n + 1
            usados.add(caminho.lower())
            z.write(audio, caminho)
            lista.append(caminho)
        z.writestr(limpar_nome(nome) + ".m3u8", "\n".join(lista) + "\n")
    return destino


def exportar(pasta, nome, faixas):
    """Gera o ZIP e entrega na pasta escolhida. Devolve (onde ficou, aviso)."""
    cfg = ler_config()
    if not (Ponte and cfg["uri"]):
        return str(gerar_zip(pasta, nome, faixas, cfg["estrutura"])), ""
    temp = gerar_zip(pasta, nome, faixas, cfg["estrutura"], TRABALHO.parent / "zip-temp")
    try:
        final = str(Ponte.salvarNaPasta(str(temp), cfg["uri"]))
        temp.unlink()
        return "%s/%s" % (cfg["pasta_nome"], final), ""
    except Exception as e:
        reserva = destino_livre(SAIDA, temp.stem)
        shutil.move(str(temp), str(reserva))
        return str(reserva), "Não consegui gravar na pasta escolhida (%s); o ZIP foi para Download." % str(e)[:150]


PAGINA = """<!doctype html><html lang=pt-BR><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
{% if e.fase == 'baixando' %}<meta http-equiv=refresh content=3>{% endif %}<title>autoipod</title>
<style>body{font-family:sans-serif;margin:16px;max-width:600px}input,button{font-size:16px;padding:8px;box-sizing:border-box}
input[type=text],input[type=url],button{width:100%;margin:3px 0}.f{border:1px solid #aaa;border-radius:8px;padding:8px;margin:10px 0}
.d{border-color:#d80;border-width:3px}img{width:90px}.p{display:flex;gap:8px;margin:6px 0}.p img{width:48px;height:48px}select,input[type=number]{font-size:16px;padding:8px}
a.b{display:block;border:1px solid #888;border-radius:6px;padding:8px;text-align:center;margin:6px 0;color:inherit;text-decoration:none}</style>
<h1>autoipod</h1>
{% if e.fase == 'baixando' %}<p>{{e.msg}}</p><p>Baixando em segundo plano...</p>
<form method=post action=/cancelar><button>Cancelar download</button></form>
{% if e.faixas %}<p>Concluídas: {{e.faixas|length}} de {{e.total}}</p>
{% for f in e.faixas|reverse %}<div class=p>{% if f.capa %}<img src="/capa/{{f.id}}">{% endif %}
<span><b>{{f.titulo}}</b><br>{{f.artista}} · {{f.album}}</span></div>{% endfor %}{% endif %}{% endif %}
{% if e.aviso %}<p><small>{{e.aviso}}</small></p>{% endif %}
{% if e.fase == 'erro' %}<p><b>Erro:</b> {{e.msg}}</p>{% endif %}
{% if e.fase == 'pronto' %}<p><b>Pronto!</b> Salvo em: {{e.zip}}</p>{% endif %}
{% if e.falhas %}<p><b>Não baixaram:</b></p><ul>{% for x in e.falhas %}<li>{{x}}</li>{% endfor %}</ul>{% endif %}
{% if e.fase in ('parado','erro','pronto') %}<a class=b href=/config>⚙️ Configurações</a>{% endif %}
{% if e.fase in ('parado','erro','pronto') or (e.fase == 'revisar' and request.args.get('url')) %}<form method=post action=/baixar>
<input type=url name=url value="{{request.args.get('url','')}}" placeholder="Cole o link da playlist" required><button>Baixar</button></form>{% endif %}
{% if e.fase == 'revisar' %}<form method=post action=/voltar><button>← Voltar / Nova playlist</button></form>
<p>Confira os dados. Borda laranja = sem certeza.</p>{% if e.duracao %}<p><small>Concluído em {{e.duracao}}</small></p>{% endif %}<form method=post action=/zip>
{% for f in e.faixas %}<div class="f {{'' if f.certo else 'd'}}">
{% if f.capa %}<img src="/capa/{{f.id}}">{% endif %}
<p><small>No YouTube: {{f.original}}</small></p>
<audio controls preload="none" src="/audio/{{f.id}}" style="width:100%;margin:6px 0"></audio>
<label><input type=checkbox name="usar{{loop.index0}}" checked> incluir</label>
{% for k,r in [('titulo','Título'),('artista','Artista'),('album','Álbum'),('faixa','Nº da faixa'),('ano','Ano')] %}
<div>{{r}}<input type=text name="{{k}}_{{f.id}}" value="{{f[k]}}"></div>{% endfor %}
</div>{% endfor %}<button>Gerar ZIP</button></form>
<script>document.addEventListener('play',function(ev){document.querySelectorAll('audio').forEach(function(a){if(a!==ev.target)a.pause()})},true)</script>{% endif %}
</html>"""


PAGINA_CONFIG = """<!doctype html><html lang=pt-BR><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Configurações</title>
<style>body{font-family:sans-serif;margin:16px;max-width:600px}button,select,a.b{font-size:16px;padding:8px;box-sizing:border-box}
button,select,a.b{width:100%;margin:4px 0}a.b{display:block;border:1px solid #888;border-radius:6px;text-align:center;color:inherit;text-decoration:none}
label{display:block;margin-top:16px}</style>
<a class=b href=/>← Voltar</a><h1>⚙️ Configurações</h1>
<h3>Local de salvamento</h3>
<p><b>{{c.pasta_nome if c.uri else saida}}</b></p>
{% if android %}<a class=b href="autoipod://escolher-pasta">Escolher pasta no Android</a>
{% if c.uri %}<form method=post action=/pasta><button>Usar a pasta Download</button></form>{% endif %}
<p><small>O Android não permite escolher a própria Download nem a raiz do armazenamento: use uma subpasta.</small></p>{% endif %}
<form method=post action=/config>
<label>Downloads simultâneos<select name=simultaneos>
{% for n in range(2,6) %}<option value="{{n}}" {{'selected' if n == c.simultaneos}}>{{n}}</option>{% endfor %}</select></label>
<label>Organização das pastas no ZIP<select name=estrutura>
{% for k,v in estruturas.items() %}<option value="{{k}}" {{'selected' if k == c.estrutura}}>{{v}}</option>{% endfor %}</select></label>
<label><input type=checkbox name=relatorio {{'checked' if c.relatorio}}> Salvar relatório de tempo</label>
<button>Salvar</button></form>
</html>"""


@app.before_request
def so_local():
    if request.host.split(":")[0] not in ("127.0.0.1", "localhost"):
        abort(403)
    origem = request.headers.get("Origin")
    if request.method == "POST" and origem and urlparse(origem).netloc != request.host:
        abort(403)


@app.get("/")
def inicio():
    return render_template_string(PAGINA, e=estado)


@app.post("/baixar")
def baixar():
    url = request.form.get("url", "").strip()
    host = urlparse(url).hostname or ""
    if not (host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")):
        estado.update(fase="erro", msg="Isso nao parece um link do YouTube.")
        return redirect("/")
    global cancelamento
    with trava:
        if estado["fase"] != "baixando":
            estado["fase"] = "baixando"
            cancelamento = threading.Event()
            threading.Thread(target=processar, args=(url, cancelamento), daemon=True).start()
    return redirect("/")


def tela_inicial():
    estado.update(fase="parado", msg="", faixas=[], falhas=[], zip="", aviso="")


@app.post("/cancelar")
def cancelar():
    with trava:
        ativo = estado["fase"] == "baixando"
        if ativo:
            cancelamento.set()
            tela_inicial()
    if ativo and Ponte:
        try:
            Ponte.cancelar()
        except Exception as e:
            print("Falha ao encerrar o yt-dlp:", e)
    return redirect("/")


@app.post("/voltar")
def voltar():
    """Botao da tela e botao Voltar do Android. Nao interrompe download."""
    with trava:
        saiu = estado["fase"] in ("revisar", "pronto", "erro")
        if saiu:
            tela_inicial()
    if request.args.get("app"):
        return "voltou" if saiu else "nada"
    return redirect("/")


@app.get("/capa/<vid>")
def capa(vid):
    if not re.fullmatch(r"[\w-]+", vid) or not estado["pasta"]:
        abort(404)
    arq = estado["pasta"] / (vid + ".jpg")
    if not arq.exists():
        abort(404)
    return arq.read_bytes(), 200, {"Content-Type": "image/jpeg", "Cache-Control": "max-age=3600"}


@app.get("/audio/<vid>")
def audio(vid):
    if not re.fullmatch(r"[\w-]+", vid) or not estado["pasta"]:
        abort(404)
    arq = estado["pasta"] / (vid + ".m4a")
    if not arq.exists():
        abort(404)
    return send_file(arq, mimetype="audio/mp4", conditional=True)


@app.get("/config")
def config():
    return render_template_string(PAGINA_CONFIG, c=ler_config(), estruturas=ESTRUTURAS,
                                  android=Ponte is not None, saida=str(SAIDA))


@app.post("/config")
def gravar_config():
    salvar_config(simultaneos=request.form.get("simultaneos", 3), estrutura=request.form.get("estrutura", ""),
                  relatorio="relatorio" in request.form)
    return redirect("/")


@app.post("/pasta")
def pasta_saida():
    """Recebe a pasta escolhida no seletor do Android; sem dados, volta para Download."""
    uri = request.form.get("uri", "")
    if uri and not uri.startswith("content://"):
        abort(400)
    salvar_config(uri=uri, pasta_nome=request.form.get("nome", "") if uri else "")
    return redirect("/config")


@app.post("/zip")
def zipar():
    if estado["fase"] != "revisar":
        return redirect("/")
    escolhidas = []
    for i, f in enumerate(estado["faixas"]):
        for k in ("titulo", "artista", "album", "faixa", "ano"):
            f[k] = request.form.get("%s_%s" % (k, f["id"]), f[k]).strip()
        (estado["pasta"] / (f["id"] + ".json")).write_text(json.dumps(f))
        if "usar%d" % i in request.form:
            escolhidas.append(f)
    try:
        onde, aviso = exportar(estado["pasta"], estado["nome"], escolhidas)
        estado.update(fase="pronto", zip=onde, aviso=aviso)
    except Exception as e:
        estado.update(fase="erro", msg=str(e)[:400])
    return redirect("/")


def servir(dados, saida):
    """Chamado pelo FlaskService no Android."""
    global TRABALHO, SAIDA
    TRABALHO, SAIDA = Path(dados) / "trabalho", Path(saida)
    app.run(host="127.0.0.1", port=8000, threaded=True, use_reloader=False)


if __name__ == "__main__":
    print("\n  Abra no navegador do celular: http://127.0.0.1:8000\n")
    app.run(host="127.0.0.1", port=8000, threaded=True)
