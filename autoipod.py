#!/usr/bin/env python3
"""autoipod: playlist do YouTube -> ZIP de M4A com tags e capas, para iPod/iTunes."""
import io, json, os, re, shutil, threading, time, zipfile
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlparse

import requests
import yt_dlp
from flask import Flask, abort, redirect, render_template_string, request
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image

BASE = Path(__file__).resolve().parent
TRABALHO = BASE / "trabalho"
SAIDA = Path.home() / "storage" / "downloads"
if not SAIDA.exists():
    SAIDA = BASE / "saida"
UA = {"User-Agent": "autoipod/1.0 (uso pessoal; https://musicbrainz.org)"}

app = Flask(__name__)
estado = {"fase": "parado", "msg": "", "pasta": None, "faixas": [], "nome": "", "falhas": [], "zip": ""}
trava = threading.Lock()
ultimo = {}
VERSAO = 3


def limpar_nome(s, padrao="Desconhecido"):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(s or "")).strip(" .")
    return s[:80].strip(" .") or padrao


def limpar_titulo(t):
    lixo = r"official|oficial|video|v[ií]deo|clipe|lyrics?|letra|legendado|tradu[cç][aã]o|audio|[aá]udio|visuali[sz]er|remaster(?:ed)?|\bhd\b|\b4k\b|\bmv\b"
    t = re.sub(r"[\(\[\{][^\)\]\}]*(?:%s|\b(?:19|20)\d\d\b)[^\)\]\}]*[\)\]\}]" % lixo, "", t or "", flags=re.I)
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


def pedir(url, params, intervalo, chave, log):
    for tentativa in range(3):
        espera = intervalo - (time.time() - ultimo.get(chave, 0))
        if espera > 0:
            time.sleep(espera)
        try:
            r = requests.get(url, params=params, headers=UA, timeout=20)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            log.append("%s falhou: %s" % (chave, str(e)[:150]))
            time.sleep(3 * (tentativa + 1))
        finally:
            ultimo[chave] = time.time()
    return {}


def buscar_itunes(titulo, artista, duracao, log):
    for pais in ("BR", "US"):
        dados = pedir("https://itunes.apple.com/search",
                      {"term": "%s %s" % (artista, titulo), "entity": "song", "limit": 50, "country": pais}, 3.1, "iTunes", log)
        opcoes = []
        for g in dados.get("results", []):
            if parecido(titulo, sem_extras(g.get("trackName"))) < 0.85 or parecido(artista, g.get("artistName")) < 0.8:
                continue
            album = g.get("collectionName") or ""
            coletanea = bool(COLETANEA.search(album)) or g.get("collectionArtistName") == "Various Artists"
            mesmo_nome = homonimo(album, g.get("artistName"))
            single = bool(re.search(r" - (Single|EP)$", album))
            versao = bool(re.search(r"\b(live|remix|ao vivo|instrumental)\b", "%s %s" % (g.get("trackName"), album), re.I))
            dif = abs(g["trackTimeMillis"] / 1000 - duracao) if g.get("trackTimeMillis") and duracao else 30
            data = (g.get("releaseDate") or "9999")[:10]
            extra = bool(re.search(r"deluxe|expanded|anniversary|edition", album, re.I))
            ordem = (coletanea, versao, single, mesmo_nome, dif >= 10, data[:4], extra, data)
            arte = (g.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
            opcoes.append((ordem, {"titulo": sem_extras(g["trackName"]), "artista": g["artistName"],
                                   "album": re.sub(r" - (Single|EP)$", "", album), "ano": data[:4] if data != "9999" else "",
                                   "faixa": str(g.get("trackNumber") or ""), "capas": [arte] if arte else [],
                                   "certo": not (coletanea or versao or mesmo_nome), "coletanea": coletanea}))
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
    q = "recording:%s AND artist:%s AND status:official" % (aspas(titulo), aspas(artista))
    dados = pedir("https://musicbrainz.org/ws/2/recording", {"query": q, "fmt": "json", "limit": 100}, 1.1, "MusicBrainz", log)
    opcoes = []
    for g in dados.get("recordings", []):
        nome_art = "".join(c.get("name", "") + c.get("joinphrase", "") for c in g.get("artist-credit", []))
        if g.get("score", 0) < 80 or parecido(titulo, sem_extras(g.get("title"))) < 0.85 or parecido(artista, nome_art) < 0.8:
            continue
        dif = abs(g["length"] / 1000 - duracao) if g.get("length") and duracao else 30
        for rel in g.get("releases", []):
            grupo = rel.get("release-group", {})
            album = rel.get("title", "")
            coletanea = bool(grupo.get("secondary-types")) or bool(COLETANEA.search(album))
            data = rel.get("date") or "9999"
            midias = rel.get("media") or []
            faixa = midias[0]["track"][0].get("number", "") if midias and midias[0].get("track") else ""
            ordem = (coletanea, rel.get("status") != "Official", grupo.get("primary-type") != "Album", homonimo(album, nome_art), data[:4], dif >= 10, data)
            opcoes.append((ordem, {"titulo": g["title"], "artista": nome_art, "album": album,
                                   "ano": data[:4] if data != "9999" else "", "faixa": faixa if str(faixa).isdigit() else "",
                                   "release": rel.get("id"),
                                   "capas": ["https://coverartarchive.org/release/%s/front-500" % rel.get("id"),
                                             "https://coverartarchive.org/release-group/%s/front-500" % grupo.get("id")],
                                   "certo": not (coletanea or homonimo(album, nome_art)) and dif < 10, "coletanea": coletanea}))
    if not opcoes:
        return None
    r = min(opcoes, key=lambda o: o[0])[1]
    if not r["faixa"]:
        r["faixa"] = numero_da_faixa(r["release"], titulo, log)
    return r


def identificar(info, log):
    pares, dur = candidatos(info), info.get("duration")
    reserva = None
    for busca in (buscar_itunes, buscar_mb):
        for titulo, artista in pares:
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


def processar(url):
    try:
        estado.update(fase="baixando", msg="Lendo a playlist...", faixas=[], falhas=[], zip="")
        with yt_dlp.YoutubeDL(opcoes_ydl(extract_flat="in_playlist")) as y:
            pl = y.extract_info(url, download=False)
        itens = [e for e in (pl.get("entries") or [pl]) if e and e.get("id")]
        if not itens:
            raise RuntimeError("Nenhum video encontrado. A playlist e privada?")
        pasta = TRABALHO / limpar_nome(pl.get("id"))
        pasta.mkdir(parents=True, exist_ok=True)
        estado.update(pasta=pasta, nome=pl.get("title") or "Playlist")
        for i, item in enumerate(itens, 1):
            vid = item["id"]
            estado["msg"] = "Musica %d de %d: %s" % (i, len(itens), item.get("title") or vid)
            ficha, audio = pasta / (vid + ".json"), pasta / (vid + ".m4a")
            if ficha.exists() and audio.exists():  # ja baixada: retoma de onde parou
                salva = json.loads(ficha.read_text())
                if salva.get("v") == VERSAO:
                    estado["faixas"].append(salva)
                    continue
            info, erro = None, ""
            for tentativa in range(3):
                try:
                    ydl = opcoes_ydl(format="bestaudio[ext=m4a]/bestaudio", noplaylist=True,
                                     outtmpl=str(pasta / "%(id)s.%(ext)s"),
                                     postprocessors=[{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}])
                    with yt_dlp.YoutubeDL(ydl) as y:
                        info = y.extract_info("https://www.youtube.com/watch?v=" + vid, download=not audio.exists())
                    if audio.exists():
                        break
                    info, erro = None, "o arquivo M4A nao foi criado"
                except Exception as e:
                    erro = str(e)
                time.sleep(3 * (tentativa + 1))
            if not info:
                estado["falhas"].append("%s: %s" % (item.get("title") or vid, erro[:200]))
                continue
            log = []
            achado, (titulo, artista) = identificar(info, log)
            f = {"id": vid, "v": VERSAO, "titulo": titulo, "artista": artista, "album": info.get("album") or "", "faixa": "",
                 "ano": str(info.get("release_year") or ""), "certo": False, "capa": False,
                 "original": info.get("title") or "", "canal": info.get("uploader") or "", "log": log}
            capas = []
            if achado:
                f.update({k: achado[k] for k in ("titulo", "artista", "album", "ano", "faixa", "certo")})
                capas = achado["capas"]
            f["album"] = f["album"] or "Desconhecido"
            f["capa"] = baixar_capa(capas + [info.get("thumbnail") or "", "https://i.ytimg.com/vi/%s/hqdefault.jpg" % vid], pasta / (vid + ".jpg"))
            ficha.write_text(json.dumps(f))
            estado["faixas"].append(f)
        SAIDA.mkdir(parents=True, exist_ok=True)
        (SAIDA / "autoipod-relatorio.txt").write_text(json.dumps(estado["faixas"], ensure_ascii=False, indent=1), encoding="utf-8")
        estado.update(fase="revisar", msg="")
    except Exception as e:
        estado.update(fase="erro", msg=str(e)[:400])


def gerar_zip(pasta, nome, faixas):
    SAIDA.mkdir(parents=True, exist_ok=True)
    destino = SAIDA / ("autoipod - %s.zip" % limpar_nome(nome))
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
            base = "%s/%s/%s%s" % (limpar_nome(f["artista"]), limpar_nome(f["album"]),
                                   "%02d - " % num if num else "", limpar_nome(f["titulo"]))
            caminho, n = base + ".m4a", 2
            while caminho.lower() in usados:
                caminho, n = "%s (%d).m4a" % (base, n), n + 1
            usados.add(caminho.lower())
            z.write(audio, caminho)
            lista.append(caminho)
        z.writestr(limpar_nome(nome) + ".m3u8", "\n".join(lista) + "\n")
    return destino


PAGINA = """<!doctype html><html lang=pt-BR><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
{% if e.fase == 'baixando' %}<meta http-equiv=refresh content=3>{% endif %}<title>autoipod</title>
<style>body{font-family:sans-serif;margin:16px;max-width:600px}input,button{font-size:16px;padding:8px;box-sizing:border-box}
input[type=text],input[type=url],button{width:100%;margin:3px 0}.f{border:1px solid #aaa;border-radius:8px;padding:8px;margin:10px 0}
.d{border-color:#d80;border-width:3px}img{width:90px}</style>
<h1>autoipod</h1>
{% if e.fase == 'baixando' %}<p>{{e.msg}}</p><p>Deixe o Termux aberto.</p>{% endif %}
{% if e.fase == 'erro' %}<p><b>Erro:</b> {{e.msg}}</p>{% endif %}
{% if e.fase == 'pronto' %}<p><b>Pronto!</b> Salvo em: {{e.zip}}</p>{% endif %}
{% if e.falhas %}<p><b>Não baixaram:</b></p><ul>{% for x in e.falhas %}<li>{{x}}</li>{% endfor %}</ul>{% endif %}
{% if e.fase in ('parado','erro','pronto') %}<form method=post action=/baixar>
<input type=url name=url placeholder="Cole o link da playlist" required><button>Baixar</button></form>{% endif %}
{% if e.fase == 'revisar' %}<p>Confira os dados. Borda laranja = sem certeza.</p><form method=post action=/zip>
{% for f in e.faixas %}<div class="f {{'' if f.certo else 'd'}}">
{% if f.capa %}<img src="/capa/{{f.id}}">{% endif %}
<p><small>No YouTube: {{f.original}}</small></p>
<label><input type=checkbox name="usar{{loop.index0}}" checked> incluir</label>
{% for k,r in [('titulo','Título'),('artista','Artista'),('album','Álbum'),('faixa','Nº da faixa'),('ano','Ano')] %}
<div>{{r}}<input type=text name="{{k}}_{{f.id}}" value="{{f[k]}}"></div>{% endfor %}
</div>{% endfor %}<button>Gerar ZIP</button></form>{% endif %}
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
    with trava:
        if estado["fase"] != "baixando":
            estado["fase"] = "baixando"
            threading.Thread(target=processar, args=(url,), daemon=True).start()
    return redirect("/")


@app.get("/capa/<vid>")
def capa(vid):
    if not re.fullmatch(r"[\w-]+", vid) or not estado["pasta"]:
        abort(404)
    arq = estado["pasta"] / (vid + ".jpg")
    if not arq.exists():
        abort(404)
    return arq.read_bytes(), 200, {"Content-Type": "image/jpeg"}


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
        destino = gerar_zip(estado["pasta"], estado["nome"], escolhidas)
        estado.update(fase="pronto", zip=str(destino))
    except Exception as e:
        estado.update(fase="erro", msg=str(e)[:400])
    return redirect("/")


if __name__ == "__main__":
    print("\n  Abra no navegador do celular: http://127.0.0.1:8000\n")
    app.run(host="127.0.0.1", port=8000, threaded=True)
