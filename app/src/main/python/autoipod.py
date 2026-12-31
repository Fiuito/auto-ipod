#!/usr/bin/env python3
"""autoipod: playlist do YouTube -> ZIP de M4A com tags e capas, para iPod/iTunes."""
import hashlib, io, json, os, re, shutil, tempfile, threading, time, unicodedata, zipfile
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote, urlparse

import requests
from flask import Flask, abort, jsonify, redirect, render_template_string, request, send_file
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image, ImageOps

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
VERSAO = 7
GENEROS_PADRAO = (
    "Rock", "Hard Rock", "Classic Rock", "Alternative Rock", "Pop", "MPB",
    "Sertanejo", "Hip-Hop/Rap", "Eletrônica", "Jazz", "Blues", "Metal",
    "Indie", "Folk", "Clássica", "Reggae", "R&B/Soul", "Punk", "Country",
    "Funk", "Forró", "Samba", "Bossa Nova", "Gospel",
)
ESTRUTURAS = {"artista_album": "Artista/Álbum/01 - Título.m4a", "artista": "Artista/01 - Título.m4a",
              "tudo_junto": "01 - Artista - Título.m4a"}
PADRAO = {"simultaneos": 3, "estrutura": "artista_album", "relatorio": True, "uri": "", "pasta_nome": ""}
TAMANHO_MAX_CAPA = 15 * 1024 * 1024  # limite para uploads manuais de capa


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


def salvar_json_atomico(destino, dados, indent=None):
    destino = Path(destino)
    destino.parent.mkdir(parents=True, exist_ok=True)
    texto = json.dumps(dados, ensure_ascii=False, indent=indent)
    fd, tmp_nome = tempfile.mkstemp(prefix="json-", suffix=".tmp", dir=str(destino.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as saida:
            saida.write(texto)
            saida.flush()
            os.fsync(saida.fileno())
        os.replace(tmp_nome, destino)
    except Exception:
        try:
            os.unlink(tmp_nome)
        except OSError:
            pass
        raise


def salvar_config(**mudancas):
    cfg = {**ler_config(), **mudancas}
    salvar_json_atomico(arquivo_config(), cfg)


def pasta_capas_salvas():
    return TRABALHO.parent / "capas_salvas"


def pasta_albuns_cache():
    return TRABALHO.parent / "albuns_cache"


def nome_chave_seguro(art, alb, ext):
    """Gera nome de arquivo estavel e sempre bem abaixo do limite de 255 bytes do Android/Linux."""
    base_nome = "%s_%s" % (art, alb)
    if len((base_nome + ext).encode("utf-8")) > 100:
        h = hashlib.sha1(base_nome.encode("utf-8")).hexdigest()[:12]
        base_nome = "%s_%s_%s" % (art[:38], alb[:38], h)
    return base_nome + ext


def arquivo_capa_salva(artista, album):
    """Caminho da capa personalizada em capas_salvas/, ou None se faltar dados ou for Desconhecido."""
    art, alb = norm(artista), norm(album)
    if not art or not alb or alb == "desconhecido":
        return None
    return pasta_capas_salvas() / nome_chave_seguro(art, alb, ".jpg")


def copiar_atomico(origem, destino):
    destino = Path(destino)
    destino.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_nome = tempfile.mkstemp(prefix="capa-", suffix=".tmp", dir=str(destino.parent))
    try:
        with os.fdopen(fd, "wb") as saida, open(origem, "rb") as entrada:
            shutil.copyfileobj(entrada, saida)
        os.replace(tmp_nome, destino)
    except Exception:
        try:
            os.unlink(tmp_nome)
        except OSError:
            pass
        raise


def aplicar_capa_salva(artista, album, destino):
    """Usa a capa personalizada de capas_salvas/ se existir para este artista + album."""
    origem = arquivo_capa_salva(artista, album)
    if not origem or not origem.exists():
        return False
    try:
        salvar_jpeg(origem.read_bytes(), destino)
        return True
    except Exception:
        return False


def salvar_capa_pessoal(origem_jpeg, artista, album):
    """Salva uma copia da capa manual em capas_salvas/<norm(artista)>_<norm(album)>.jpg."""
    destino = arquivo_capa_salva(artista, album)
    if not destino:
        return None
    copiar_atomico(origem_jpeg, destino)
    return destino


def url_capa_permitida(url):
    p = urlparse(url or "")
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not host:
        return False
    return (host == "coverartarchive.org" or host == "archive.org" or host.endswith(".archive.org")
            or host.endswith(".mzstatic.com") or host.endswith(".ytimg.com"))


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


VERSOES = r"\b(?:remix(?:es)?|mix|live|ao vivo|acoustic|ac[uú]stico|instrumentals?|karaoke|demo|reprise|version|vers[aã]o|edit|part|pt|parte)\b"


def sem_extras(t):
    """Tira feat./remaster e subtitulo de trilha no FIM do titulo; mantem variacoes de audio."""
    t = re.sub(r"\s*[\(\[](?:feat|ft|with|remaster|\d{4})[^\)\]]*[\)\]]", "", t or "", flags=re.I)
    t = re.sub(r"\s+-\s+(?:\d{4}\s+)?remaster.*$", "", t, flags=re.I)
    m = re.search(r"(?<=\S)\s+[\(\[]([^\(\)\[\]]*)[\)\]]\s*$", t)
    if m and not re.search(VERSOES, m.group(1), re.I):
        t = t[:m.start()]
    return t.strip()


COLETANEA = re.compile(r"highlights|greatest|best of|\bhits\b|collection|essential|anthology|soundtrack|trilha|karaoke|tribute|"
                       r"\bnow that\b|stereo mixes|box\s+(?:set|cd|de|\d+)|^box\b|\bcaixa\b|the complete|\bgold\b|\bplatinum\b|retrospective|"
                       r"colet[aâ]nea|compila[cç][aã]o|grandes sucessos|\bsucessos\b|o melhor de|antologia|essencial|acervo|"
                       r"obra completa|integral|\bcd\s*[2-9]\b|s[eé]rie ouro|mestres? da|discografia|sele[cç][aã]o", re.I)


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


def sem_acento(t):
    return "".join(c for c in unicodedata.normalize("NFKD", str(t or "")) if not unicodedata.combining(c))


def norm(t):
    return re.sub(r"\W+", "", (t or "").lower())


def norm_busca(t):
    return re.sub(r"\W+", "", sem_acento(t).lower())


def edicao_album(album):
    """Detecta indicacao explicita de regiao/edicao (us/uk/jp/br) em nomes de album."""
    s = sem_acento(album or "")
    grupos = re.findall(r"[\(\[]([^\)\]]*)[\)\]]", s)
    m_suf = re.search(r"\s[-–—]\s([^\(\[\]]+)$", s)
    if m_suf:
        grupos.append(m_suf.group(1))
    alvo = " ".join(grupos).lower()
    if re.search(r"\b(us|usa|u\.s\.|american)(?:\s+(?:version|edition|release|mix))?\b", alvo):
        return "us"
    if re.search(r"\b(uk|u\.k\.|british)(?:\s+(?:version|edition|release|mix))?\b", alvo):
        return "uk"
    if re.search(r"\b(japan|japanese|jp)(?:\s+(?:version|edition|release|bonus))?\b", alvo):
        return "jp"
    if re.search(r"\b(brazil|brazilian|brasil|br)(?:\s+(?:version|edition|release))?\b", alvo):
        return "br"
    return ""


_SUFIXO_ALBUM = re.compile(
    r"\b(?:remaster(?:ed)?|deluxe|expanded|anniversary|collector'?s?|special|standard|bonus(?:\s+track)?|"
    r"limited|super\s+deluxe|reissue|mono|stereo|edition|edi[cç][aã]o|version|vers[aã]o|"
    r"us|usa|u\.s\.|uk|u\.k\.|jp|japan|japanese|br|brasil|brazil|original\s+motion\s+picture|"
    r"feat|ft|with|explicit|clean|digital|vinyl|cd|lp)\b|\b(?:19|20)\d{2}\b",
    re.I,
)
_ALBUM_VIVO = re.compile(r"\b(?:live|ao\s+vivo|acoustic|ac[uú]stico|unplugged|remix(?:es)?)\b", re.I)


def limpar_nome_album(album):
    """Remove sufixos de remaster/edicao/regiao para agrupar e comparar albuns (mantem Live/Unplugged/Acoustic)."""
    t = (album or "").strip()
    t = re.sub(r"\s*-\s*(?:Single|EP)$", "", t, flags=re.I)
    def _limpar_par(m):
        conteudo = m.group(1).strip()
        if _ALBUM_VIVO.search(conteudo):
            return m.group(0)
        if _SUFIXO_ALBUM.search(conteudo):
            return ""
        return m.group(0)
    t = re.sub(r"\s*[\(\[]([^\)\]]*)[\)\]]", _limpar_par, t)
    t = re.sub(
        r"\s+[-–—:]\s+(?:[^-–—]*\b(?:remaster(?:ed)?|deluxe|expanded|anniversary|special\s+edition|bonus\s+track|"
        r"reissue|edition|version)\b.*)$",
        "", t, flags=re.I,
    )
    return re.sub(r"\s+", " ", t).strip() or (album or "").strip()


def chave_album(album):
    """Chave de agrupamento local/cache: une Remaster/Deluxe e preserva edicoes explicitas (US/UK/JP)."""
    base_k = norm_busca(limpar_nome_album(album)) or "desconhecido"
    if base_k == "desconhecido":
        return "desconhecido"
    ed = edicao_album(album)
    if ed in ("us", "uk", "jp"):
        return "%s_%s" % (base_k, ed)
    return base_k


_NAO_GENERO_MB = {
    "seen live", "favorite", "favorites", "favourites", "albums i own", "owned",
    "under 2000 listeners", "fixme", "check", "vinyl", "cd", "mp3", "flac",
    "brazil", "brazilian", "usa", "us", "uk", "american", "british", "english",
    "male vocalists", "female vocalists", "awesome", "great", "love", "classic",
    "spotify", "itunes", "youtube", "to listen", "best", "top", "good",
    "album", "single", "ep", "live", "compilation", "soundtrack", "favorite albums",
}
_SIGLAS_GENERO = {
    "mpb": "MPB", "r&b": "R&B", "rnb": "R&B", "r&b/soul": "R&B/Soul",
    "edm": "EDM", "idm": "IDM", "ost": "OST", "k-pop": "K-Pop",
    "j-rock": "J-Rock", "j-pop": "J-Pop", "c-pop": "C-Pop", "d&b": "D&B",
    "hip-hop": "Hip-Hop", "hip hop": "Hip-Hop", "hip-hop/rap": "Hip-Hop/Rap",
    "lo-fi": "Lo-Fi", "lofi": "Lo-Fi", "synth-pop": "Synth-Pop",
    "alt-rock": "Alt-Rock", "post-punk": "Post-Punk", "pop/rock": "Pop/Rock",
    "bossa nova": "Bossa Nova", "rock and roll": "Rock & Roll",
    "rock & roll": "Rock & Roll", "uk garage": "UK Garage", "id": "IDM",
}


def formatar_genero(nome):
    s = re.sub(r"\s+", " ", str(nome or "")).strip()
    if not s:
        return ""
    exato = _SIGLAS_GENERO.get(s.lower())
    if exato:
        return exato
    if "/" in s:
        partes = [formatar_genero(p) for p in s.split("/") if p.strip()]
        return "/".join(p for p in partes if p)
    return s.title()


def escolher_genero_mb(genres=None, tags=None):
    """Prefere generos oficiais do MusicBrainz; fallback em tags filtradas por relevancia."""
    gens = [g for g in (genres or []) if isinstance(g, dict) and (g.get("name") or "").strip()]
    if gens:
        gens.sort(key=lambda g: (-(g.get("count") or 0), g.get("name", "")))
        return formatar_genero(gens[0]["name"])
    candidatos_t = []
    for t in (tags or []):
        if not isinstance(t, dict):
            continue
        nome = re.sub(r"\s+", " ", (t.get("name") or "")).strip()
        low = nome.lower()
        if (not nome or len(nome) < 2 or len(nome) > 30 or low in _NAO_GENERO_MB
                or re.fullmatch(r"(?:19|20)?\d{2}s?|\d+", low)):
            continue
        cnt = int(t.get("count") or 0)
        if cnt < 0:
            continue
        candidatos_t.append((-cnt, nome))
    if not candidatos_t:
        return ""
    candidatos_t.sort()
    return formatar_genero(candidatos_t[0][1])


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


def _capa_url_segura(url):
    u = str(url or "").strip()
    if not u:
        return ""
    if re.fullmatch(r"/(?:capa|capa_local|capa_salva)/[\w./-]+(?:\?\w+=\d+)?", u) and ".." not in u:
        return u
    return u if url_capa_permitida(u) else ""


def _sufixo_titulo(texto):
    t = texto or ""
    return " ".join(re.findall(r"[\(\[]([^\)\]]*)[\)\]]", t) + re.findall(r"\s[-–—]\s(.+)$", t))


def _variantes_candidato(titulo_cand, album_cand="", disambig="", secundarios=None):
    """Detecta variantes (live/acustico/remix/instrumental) sem falsos positivos em titulos como 'Live and Let Die' ou 'Cover Me'."""
    v = pedida(titulo_cand or "")
    suf = _sufixo_titulo(titulo_cand)
    if re.search(r"\b(?:instrumentals?|karaoke)\b", suf, re.I):
        v.add("instrumental")
    extras = " ".join([disambig or ""] + list(secundarios or []))
    if album_cand and not (norm(base(album_cand)) == norm(base(titulo_cand)) and not pedida(album_cand)):
        extras += " " + album_cand
    v |= tipos(extras)
    if re.search(r"\b(?:instrumentals?|karaoke)\b", extras, re.I):
        v.add("instrumental")
    return v


def _badges_variante(titulo="", album="", raw_album="", disambig="", secundarios=None, primary_type="", coletanea=False):
    """Gera badges compactos de variante para autocomplete e Outras versoes."""
    alb_ref = raw_album or album or ""
    suf = _sufixo_titulo(titulo)
    secs = list(secundarios or [])
    extras = " ".join([suf, disambig or ""] + secs)
    if alb_ref and not (titulo and norm(base(alb_ref)) == norm(base(titulo)) and not pedida(alb_ref)):
        extras += " " + alb_ref
    badges = []
    def marcar_b(nome):
        if nome not in badges:
            badges.append(nome)
    if re.search(r"\b(?:instrumentals?|karaoke)\b", extras, re.I):
        marcar_b("Instrumental")
    if re.search(r"\b(?:live|ao\s+vivo)\b", extras, re.I) or "Live" in secs:
        marcar_b("Ao vivo")
    if re.search(r"\b(?:acoustic|ac[uú]stico|unplugged)\b", extras, re.I):
        marcar_b("Acústico")
    if re.search(r"\bremix(?:es)?\b", extras, re.I) or "Remix" in secs:
        marcar_b("Remix")
    if re.search(r"\bremaster(?:ed)?\b", (titulo or "") + " " + alb_ref, re.I):
        marcar_b("Remaster")
    if re.search(r"\s[-–—]\s*(?:Single|EP)$", raw_album or "", re.I) or (primary_type or "").lower() in ("single", "ep"):
        marcar_b("Single/EP")
    if re.search(r"\b(?:covers?|tribute)\b", " ".join([suf, alb_ref, disambig or ""]), re.I):
        marcar_b("Cover")
    if coletanea or bool(COLETANEA.search(alb_ref)) or any(x in ("Compilation", "Soundtrack") for x in secs):
        marcar_b("Coletânea")
    return badges


def _palavras_norm(t):
    return " ".join(re.findall(r"[a-z0-9]+", sem_acento(t).lower()))


def _score_match_ac(q_texto, cand_texto, min_ratio=0.72, usar_limpar_album=False):
    """Retorna (tier, -ratio) se candidato conferir com a consulta, ou None caso contrario."""
    q_ref = limpar_nome_album(q_texto) if usar_limpar_album else q_texto
    c_ref = limpar_nome_album(cand_texto) if usar_limpar_album else cand_texto
    qn, cn = norm_busca(q_ref), norm_busca(c_ref)
    if not qn or not cn:
        return None
    if cn == qn:
        return (0, -1.0)
    sim = SequenceMatcher(None, qn, cn).ratio()
    if len(qn) >= 2 and cn.startswith(qn):
        return (1, -round(max(sim, 0.85), 4))
    qw, cw = _palavras_norm(q_ref), _palavras_norm(c_ref)
    if len(qn) >= 3 and qw and cw and re.search(r"(?<![a-z0-9])" + re.escape(qw) + r"(?![a-z0-9])", cw):
        return (2, -round(sim, 4))
    if not usar_limpar_album:
        q_raw_n, c_raw_n = norm_busca(q_texto), norm_busca(cand_texto)
        if q_raw_n and c_raw_n:
            sim_raw = SequenceMatcher(None, q_raw_n, c_raw_n).ratio()
            sim = max(sim, sim_raw)
    if sim >= min_ratio:
        return (3, -round(sim, 4))
    return None


def _extrair_faixa_disco_mb(midias):
    """Extrai (faixa, disco) de uma lista de midias MusicBrainz, cobrindo discos secundarios."""
    lista = [m for m in (midias or []) if isinstance(m, dict)]
    if not lista:
        return "", "1"
    escolhida = next((m for m in lista if m.get("track") or m.get("tracks")), lista[0])
    trilhas = escolhida.get("track") or escolhida.get("tracks") or []
    faixa = ""
    if trilhas and isinstance(trilhas[0], dict):
        t0 = trilhas[0]
        num = str(t0.get("number") or "").strip()
        pos_t = str(t0.get("position") or "").strip()
        if num.isdigit():
            faixa = str(int(num))
        elif pos_t.isdigit():
            faixa = str(int(pos_t))
        else:
            m_num = re.fullmatch(r"(?:\d+[-.])?(\d+)", num)
            if m_num:
                faixa = str(int(m_num.group(1)))
    pos_d = str(escolhida.get("position") or "").strip()
    disco = str(int(pos_d)) if pos_d.isdigit() and int(pos_d) > 0 else "1"
    return faixa, disco


def _parece_all_caps(texto):
    letras = [c for c in (texto or "") if c.isalpha()]
    return len(letras) >= 4 and all(c.isupper() for c in letras)


def _eh_capa_manual(f):
    return bool(f and (f.get("capa_manual") or f.get("capa_origem") == "manual"))


def reservar(chave, intervalo, max_espera=None):
    """Espera a vez de chamar o servico; se max_espera for excedido, desiste sem bloquear."""
    with trava_ritmo:
        agora = time.time()
        vez = max(agora, proximo.get(chave, 0))
        espera = max(0.0, vez - agora)
        if max_espera is not None and espera > max_espera:
            return False
        proximo[chave] = vez + max(intervalo, penalidade.get(chave, 0))
    if espera > 0:
        time.sleep(espera)
    return True


def dica_dvd(titulo):
    """Texto de '(DVD Nome do Show)' no fim do titulo, normalizado."""
    m = re.search(r"[\(\[]([^\)\]]*\bdvd\b[^\)\]]*)[\)\]]", titulo, re.I)
    return norm(m.group(1)) if m else ""


def pedir(url, params, intervalo, chave, log, timeout=20, max_espera=None, tentativas=3):
    for tentativa in range(max(1, tentativas)):
        if not reservar(chave, intervalo, max_espera=max_espera):
            log.append("%s ocupado (espera > %.1fs)" % (chave, max_espera))
            return {}
        try:
            r = requests.get(url, params=params, headers=UA, timeout=timeout)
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
            if ocupado and (tentativa >= 1 or max_espera is not None):
                break
            if max_espera is not None and espera > max_espera:
                break
    return {}


_BADGE_PARA_VARIANTE = {
    "Instrumental": "instrumental",
    "Ao vivo": "live",
    "Acústico": "acustico",
    "Remix": "remix",
    "Cover": "cover",
}


def _variantes_chave_alt(item):
    titulo = item.get("titulo") or ""
    album = item.get("album") or ""
    vars_ch = set(_variantes_candidato(titulo, album))
    if re.search(r"\b(?:covers?|tribute)\b", _sufixo_titulo(titulo) + " " + album, re.I):
        vars_ch.add("cover")
    for b in (item.get("badges") or []):
        v = _BADGE_PARA_VARIANTE.get(b)
        if v:
            vars_ch.add(v)
    return tuple(sorted(vars_ch))


def _chave_dedup_alt(item):
    return (
        norm_busca(item.get("titulo")),
        norm_busca(item.get("artista")),
        chave_album(item.get("album")),
        _variantes_chave_alt(item),
    )


def _capas_validas_item(item):
    vistas, out = set(), []
    for u in list(item.get("capas") or []) + ([item.get("capa")] if item.get("capa") else []):
        u_ok = _capa_url_segura(u)
        if u_ok and u_ok not in vistas:
            vistas.add(u_ok)
            out.append(u_ok)
    return out


def _duracao_item(item):
    d = _numero_int(item.get("duracao"), 0)
    if d > 0:
        return d
    return _numero_int(item.get("duracao_seg"), 0)


def _chave_ordem_segura(ordem):
    if isinstance(ordem, tuple):
        return tuple((0, int(x)) if isinstance(x, bool) else (0, x) if isinstance(x, (int, float)) else (1, str(x)) for x in ordem)
    return ((0, ordem) if isinstance(ordem, (int, float, bool)) else (1, str(ordem)),)


def _mesclar_alternativas(vencedor, outro):
    merged = dict(vencedor)
    capas_m = _capas_validas_item(vencedor)
    vistos_c = set(capas_m)
    for u in _capas_validas_item(outro):
        if u not in vistos_c:
            vistos_c.add(u)
            capas_m.append(u)
    if "capas" in vencedor or "capas" in outro:
        merged["capas"] = capas_m
    if "capa" in vencedor or "capa" in outro:
        merged["capa"] = capas_m[0] if capas_m else ""
    dur_v, dur_o = _duracao_item(vencedor), _duracao_item(outro)
    dur_m = dur_v if dur_v > 0 else dur_o
    if dur_m > 0:
        if "duracao" in vencedor or "duracao" in outro or "duracao_seg" not in vencedor:
            merged["duracao"] = dur_m
        if "duracao_seg" in vencedor or "duracao_seg" in outro:
            merged["duracao_seg"] = dur_m
    faixa_v, faixa_o = str(vencedor.get("faixa") or "").strip(), str(outro.get("faixa") or "").strip()
    if (not faixa_v.isdigit() and faixa_o.isdigit()) or (not faixa_v and faixa_o):
        merged["faixa"] = faixa_o
    disco_v, disco_o = str(vencedor.get("disco") or "").strip(), str(outro.get("disco") or "").strip()
    if (_numero_int(disco_v, 0) <= 0 and _numero_int(disco_o, 0) > 0) or (not disco_v and disco_o):
        merged["disco"] = disco_o
    ano_v, ano_o = str(vencedor.get("ano") or "").strip(), str(outro.get("ano") or "").strip()
    if (not re.fullmatch(r"\d{4}", ano_v) and re.fullmatch(r"\d{4}", ano_o)) or (not ano_v and ano_o):
        merged["ano"] = ano_o
    gen_v = formatar_genero(vencedor.get("genero"))
    gen_o = formatar_genero(outro.get("genero"))
    if not gen_v and gen_o:
        merged["genero"] = gen_o
    if not merged.get("badges") and outro.get("badges"):
        merged["badges"] = list(outro.get("badges") or [])
    return merged


def _dedup_alternativas(lista, limite=6, excluir_chave=None):
    """Agrupa duplicatas entre fontes preservando variantes reais e mesclando campos mais completos."""
    grupos = {}
    for ordem, item in lista:
        chave = _chave_dedup_alt(item)
        if excluir_chave is not None and chave == excluir_chave:
            continue
        capas_ok = _capas_validas_item(item)
        dur_val = _duracao_item(item)
        ano = str(item.get("ano") or "")
        ano_ord = ano if re.fullmatch(r"\d{4}", ano) else "9999"
        has_faixa = 0 if str(item.get("faixa") or "").isdigit() else 1
        ordem_k = _chave_ordem_segura(ordem)
        qualidade = (0 if capas_ok else 1, 0 if dur_val > 0 else 1, ano_ord, has_faixa, ordem_k)
        atual = grupos.get(chave)
        if atual is None:
            grupos[chave] = (qualidade, ordem_k, dict(item))
        else:
            q_at, ord_at, item_at = atual
            if qualidade < q_at:
                grupos[chave] = (qualidade, min(ord_at, ordem_k), _mesclar_alternativas(item, item_at))
            else:
                grupos[chave] = (q_at, min(ord_at, ordem_k), _mesclar_alternativas(item_at, item))
    escolhidos = sorted(grupos.values(), key=lambda g: g[1])
    out = [g[2] for g in escolhidos]
    return out[:limite] if limite is not None else out


def _coletar_cids_resgate(resultados, artista, cids_ja_buscados=None):
    """Seleciona collectionIds de albuns de estudio do mesmo artista para resgate via /lookup."""
    ja = cids_ja_buscados or set()
    cands = {}
    for g in resultados or []:
        cid = g.get("collectionId")
        if not cid:
            continue
        cid_s = str(cid).strip()
        if not cid_s.isdigit() or cid_s in ja:
            continue
        col = (g.get("collectionName") or "").strip()
        if not col:
            continue
        art_cand = (g.get("artistName") or "").strip()
        col_art = (g.get("collectionArtistName") or "").strip()
        if artista and parecido(artista, art_cand) < 0.8 and (not col_art or parecido(artista, col_art) < 0.8):
            continue
        if (COLETANEA.search(col) or col_art == "Various Artists"
                or _variantes_candidato("", col) or re.search(r" - (Single|EP)$", col)):
            continue
        if _numero_int(g.get("discCount"), 1) >= 3 or _numero_int(g.get("discNumber"), 1) >= 3:
            continue
        expl = 0 if (g.get("collectionExplicitness") or "").lower() == "explicit" else 1
        data_c = (g.get("releaseDate") or "9999")[:10]
        rank_c = (expl, data_c, cid_s)
        if cid_s not in cands or rank_c < cands[cid_s]:
            cands[cid_s] = rank_c
    return [cid_s for cid_s, _ in sorted(cands.items(), key=lambda kv: kv[1])]


def _avaliar_item_itunes(g, titulo, artista, duracao, quer, dica):
    tit_raw = g.get("trackName")
    if not tit_raw:
        return None
    aceita, firme = confere(titulo, artista, tit_raw, g.get("artistName"))
    album = g.get("collectionName") or ""
    tem = _variantes_candidato(tit_raw, album)
    if not aceita or not quer <= tem:
        return None
    disc_num = max(1, _numero_int(g.get("discNumber"), 1))
    disc_count = max(disc_num, _numero_int(g.get("discCount"), 1))
    quer_box = bool(re.search(r"\b(?:box|complete|colet[aâ]nea|compila[cç][aã]o)\b", titulo, re.I))
    box_set = disc_num >= 3 or disc_count >= 3 or bool(re.search(r"\bbox\s+(?:set|cd|de|\d+)\b|^box\b|\bcaixa\b|the complete|obra completa", album, re.I))
    coletanea = (bool(COLETANEA.search(album)) or g.get("collectionArtistName") == "Various Artists"
                 or (box_set and not quer_box))
    multi_disco = disc_num >= 2 and not quer_box
    mesmo_nome = homonimo(album, g.get("artistName"))
    single = bool(re.search(r" - (Single|EP)$", album))
    versao = bool((tem - quer) & {"live", "remix", "instrumental"})
    dur_s = round(g["trackTimeMillis"] / 1000) if g.get("trackTimeMillis") else 0
    dif = abs(dur_s - duracao) if dur_s and duracao else 30
    dif_grande = dif >= 10
    data = (g.get("releaseDate") or "9999")[:10]
    extra = bool(re.search(r"deluxe|expanded|anniversary|edition", album, re.I))
    no_dvd = len(norm(album)) if dica and norm(album) and norm(album) in dica else 0
    all_caps = _parece_all_caps(tit_raw) or _parece_all_caps(album)
    ordem = (-no_dvd, coletanea, versao, multi_disco, single, mesmo_nome, all_caps, dif_grande, data[:4], extra, data)
    arte = _capa_url_segura((g.get("artworkUrl100") or "").replace("100x100bb", "600x600bb"))
    album_limpo = re.sub(r" - (Single|EP)$", "", album)
    item = {"titulo": sem_extras(tit_raw), "artista": g["artistName"],
            "album": album_limpo, "ano": data[:4] if data != "9999" else "",
            "faixa": str(g.get("trackNumber") or ""),
            "disco": str(disc_num),
            "disc_count": disc_count,
            "genero": formatar_genero(g.get("primaryGenreName")),
            "duracao": dur_s, "fonte": "iTunes",
            "capas": [arte] if arte else [],
            "certo": firme and not (coletanea or versao or mesmo_nome),
            "coletanea": coletanea, "versao": versao,
            "box_set": box_set,
            "multi_disco": multi_disco, "single": single,
            "all_caps": all_caps, "dif_grande": dif_grande,
            "badges": _badges_variante(tit_raw, album_limpo, raw_album=album, coletanea=coletanea)}
    return ordem, item


def buscar_itunes(titulo, artista, duracao, log, coletar=None):
    quer, dica = pedida(titulo), dica_dvd(titulo)
    opcoes = []
    cids_buscados = set()
    lookups_feitos = 0

    def tem_estudio_limpo():
        return any(
            not o[1].get("coletanea") and not o[1].get("versao")
            and not o[1].get("single") and not homonimo(o[1].get("album"), o[1].get("artista"))
            for o in opcoes
        )

    for pais in ("BR", "US"):
        dados = pedir("https://itunes.apple.com/search",
                      {"term": " ".join([artista, base(titulo) if quer or dica else titulo] + (["live"] if "live" in quer else [])).strip(), "entity": "song", "limit": 50, "country": pais}, 1.2, "iTunes", log)
        resultados = dados.get("results", [])
        for g in resultados:
            av = _avaliar_item_itunes(g, titulo, artista, duracao, quer, dica)
            if av is not None:
                opcoes.append(av)
        # Resgate generico de faixas explicitas omitidas pelo /search via /lookup (max 2 chamadas)
        if not tem_estudio_limpo() and lookups_feitos < 2:
            for cid_s in _coletar_cids_resgate(resultados, artista, cids_buscados):
                if lookups_feitos >= 2 or tem_estudio_limpo():
                    break
                cids_buscados.add(cid_s)
                lookups_feitos += 1
                lk = pedir("https://itunes.apple.com/lookup",
                           {"id": cid_s, "entity": "song", "limit": 200, "country": pais}, 1.2, "iTunes", log)
                for g in lk.get("results", []):
                    if g.get("wrapperType") == "track" and g.get("kind") == "song":
                        av = _avaliar_item_itunes(g, titulo, artista, duracao, quer, dica)
                        if av is not None:
                            opcoes.append(av)
        # So retorna cedo de BR se ja houver opcao de estudio limpa (disco 1) e alternativas distintas
        if pais == "BR" and opcoes:
            melhor = min(opcoes, key=lambda o: o[0])
            m = melhor[1]
            qtd_alb = len({chave_album(o[1]["album"]) for o in opcoes})
            if (m["certo"] and not m.get("multi_disco") and not m.get("single")
                    and not m.get("all_caps") and not m.get("dif_grande") and qtd_alb >= 2):
                if coletar is not None:
                    coletar.extend(opcoes)
                return m
    if not opcoes:
        return None
    if coletar is not None:
        coletar.extend(opcoes)
    return min(opcoes, key=lambda o: o[0])[1]


def numero_da_faixa(release, titulo, log):
    dados = pedir("https://musicbrainz.org/ws/2/release/%s" % release, {"inc": "recordings", "fmt": "json"}, 1.1, "MusicBrainz", log)
    for d_idx, disco in enumerate(dados.get("media", []), 1):
        pos_disco = str(disco.get("position") or d_idx)
        for t in disco.get("tracks", []):
            if parecido(titulo, sem_extras(t.get("title"))) > 0.9:
                num = str(t.get("number") or t.get("position") or "").strip()
                if num.isdigit():
                    num = str(int(num))
                return num, pos_disco
    return "", ""


def genero_mb_do_grupo(rg_id, rec_id, log):
    """Busca generos/tags oficiais no MusicBrainz (release-group primeiro, depois recording)."""
    if rg_id:
        det = pedir("https://musicbrainz.org/ws/2/release-group/%s" % rg_id,
                    {"inc": "genres+tags", "fmt": "json"}, 1.1, "MusicBrainz", log)
        gen = escolher_genero_mb(det.get("genres"), det.get("tags"))
        if gen:
            return gen
    if rec_id:
        det = pedir("https://musicbrainz.org/ws/2/recording/%s" % rec_id,
                    {"inc": "genres+tags", "fmt": "json"}, 1.1, "MusicBrainz", log)
        return escolher_genero_mb(det.get("genres"), det.get("tags"))
    return ""


def buscar_mb(titulo, artista, duracao, log, coletar=None):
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
        dur_s = round(g["length"] / 1000) if g.get("length") else 0
        dif = abs(dur_s - duracao) if dur_s and duracao else 30
        for rel in g.get("releases", []):
            grupo = rel.get("release-group", {})
            album = rel.get("title", "")
            secundarios = list(grupo.get("secondary-types") or [])
            tem = _variantes_candidato(g.get("title"), album, g.get("disambiguation"), secundarios)
            if not quer <= tem:
                continue
            if "live" in quer:
                secundarios = [x for x in secundarios if x != "Live"]
            primary_type = grupo.get("primary-type") or ""
            data = rel.get("date") or "9999"
            midias = rel.get("media") or []
            faixa, disco = _extrair_faixa_disco_mb(midias)
            disco_int = _numero_int(disco, 1)
            disc_count = max(disco_int, len([m for m in midias if isinstance(m, dict)]), _numero_int(rel.get("medium-count"), 0))
            quer_box = bool(re.search(r"\b(?:box|complete|colet[aâ]nea|compila[cç][aã]o)\b", titulo, re.I))
            box_set = disco_int >= 3 or disc_count >= 3 or bool(re.search(r"\bbox\s+(?:set|cd|de|\d+)\b|^box\b|\bcaixa\b|the complete|obra completa", album, re.I))
            versao = bool((tem - quer) & {"live", "remix", "instrumental"})
            coletanea = (bool(secundarios) or bool(COLETANEA.search(album))
                         or ("instrumental" in tem and "instrumental" not in quer)
                         or (box_set and not quer_box))
            multi_disco = disco_int >= 2 and not quer_box
            single = primary_type.lower() in ("single", "ep")
            dif_grande = dif >= 10
            gen_busca = escolher_genero_mb(g.get("genres"), (g.get("tags") or []) + (grupo.get("tags") or []))
            all_caps = _parece_all_caps(g.get("title")) or _parece_all_caps(album)
            ordem = (coletanea, versao, multi_disco, rel.get("status") != "Official", primary_type != "Album", homonimo(album, nome_art), all_caps, dif_grande, data[:4], data)
            capas_mb = []
            if rel.get("id"):
                capas_mb.append("https://coverartarchive.org/release/%s/front-500" % rel.get("id"))
            if grupo.get("id"):
                capas_mb.append("https://coverartarchive.org/release-group/%s/front-500" % grupo.get("id"))
            badges_mb = _badges_variante(
                g.get("title"), album, raw_album=album,
                disambig=g.get("disambiguation") or "", secundarios=secundarios,
                primary_type=primary_type, coletanea=coletanea,
            )
            opcoes.append((ordem, {"titulo": g["title"], "artista": nome_art, "album": album,
                                   "ano": data[:4] if data != "9999" else "", "faixa": faixa if str(faixa).isdigit() else "",
                                   "disco": str(disco_int), "genero": gen_busca, "duracao": dur_s, "fonte": "MusicBrainz",
                                   "release": rel.get("id"), "release_group": grupo.get("id"), "recording": g.get("id"),
                                   "capas": capas_mb,
                                   "certo": firme and not (coletanea or versao or homonimo(album, nome_art)) and not dif_grande,
                                   "coletanea": coletanea, "versao": versao,
                                   "multi_disco": multi_disco, "single": single,
                                   "all_caps": all_caps, "dif_grande": dif_grande,
                                   "badges": badges_mb}))
    if not opcoes:
        return None
    if coletar is not None:
        coletar.extend(opcoes)
    r = min(opcoes, key=lambda o: o[0])[1]
    if not r["faixa"] and r.get("release"):
        num, disco = numero_da_faixa(r["release"], titulo, log)
        r["faixa"] = num
        if disco:
            r["disco"] = disco
    if not r.get("genero"):
        r["genero"] = genero_mb_do_grupo(r.get("release_group"), r.get("recording"), log)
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


def _anexar_alternativas(escolhido, bruto, limite=6):
    if not escolhido:
        return escolhido
    chave_esc = _chave_dedup_alt(escolhido)
    alts = []
    for o in _dedup_alternativas(bruto, limite=limite, excluir_chave=chave_esc):
        capas_ok = [u for u in (o.get("capas") or []) if _capa_url_segura(u)]
        alts.append({
            "fonte": o.get("fonte", ""), "titulo": o.get("titulo", ""), "artista": o.get("artista", ""),
            "album": o.get("album", ""), "ano": o.get("ano", ""), "faixa": str(o.get("faixa") or ""),
            "disco": str(o.get("disco") or "1"), "genero": formatar_genero(o.get("genero")),
            "duracao": int(o.get("duracao") or 0), "capa": capas_ok[0] if capas_ok else "",
            "coletanea": bool(o.get("coletanea")), "versao": bool(o.get("versao")),
            "badges": list(o.get("badges") or []),
        })
    escolhido["alternativas"] = alts
    return escolhido


def _rank_identificar(r):
    ano = str(r.get("ano") or "")
    ano_ord = ano if re.fullmatch(r"\d{4}", ano) else "9999"
    return (
        bool(r.get("coletanea")),
        bool(r.get("versao")),
        bool(r.get("multi_disco")),
        not bool(r.get("certo")),
        bool(r.get("single")),
        ano_ord,
    )


def _qtd_albuns_distintos(bruto):
    return len({(norm_busca(o.get("titulo")), norm_busca(o.get("artista")), chave_album(o.get("album"))) for _, o in bruto})


def identificar(info, log):
    pares, dur = candidatos(info), info.get("duration")
    melhor, bruto = None, []
    for lote in (pares, None):
        lista = pares if lote is not None else sem_separador(info)
        for titulo, artista in lista:
            for busca in (buscar_itunes, buscar_mb):
                r = busca(titulo, artista, dur, log, coletar=bruto)
                if r and (melhor is None or _rank_identificar(r) < _rank_identificar(melhor)):
                    melhor = r
                # Encerra cedo apenas com edicao limpa de estudio (disco 1) e alternativas ja coletadas
                if (melhor and not melhor.get("coletanea") and not melhor.get("versao")
                        and not melhor.get("multi_disco") and melhor.get("certo")
                        and _qtd_albuns_distintos(bruto) >= 2):
                    return _anexar_alternativas(melhor, bruto), pares[0]
    return _anexar_alternativas(melhor, bruto), pares[0]


def salvar_jpeg(dados, destino):
    destino = Path(destino)
    destino.parent.mkdir(parents=True, exist_ok=True)
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(dados))).convert("RGB")
    lado = min(img.size)
    if img.width != img.height or lado != 500:
        x, y = (img.width - lado) // 2, (img.height - lado) // 2
        img = img.crop((x, y, x + lado, y + lado)).resize((500, 500))
    fd, tmp_nome = tempfile.mkstemp(prefix="capa-", suffix=".tmp", dir=str(destino.parent))
    try:
        with os.fdopen(fd, "wb") as fp:
            img.save(fp, "JPEG", quality=90, progressive=False)
        os.replace(tmp_nome, destino)
    except Exception:
        try:
            os.unlink(tmp_nome)
        except OSError:
            pass
        raise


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


def capa_existe(url):
    try:
        r = requests.head(url, headers=UA, allow_redirects=False, timeout=5)
        return r.status_code in (200, 301, 302, 303, 307, 405)
    except Exception:
        return False


def buscar_capas_opcoes(album, artista, limite=6):
    """Retorna ate `limite` opcoes de capa: capas_salvas/ -> iTunes (album) -> MusicBrainz/CAA."""
    album, artista = (album or "").strip(), (artista or "").strip()
    album_busca = "" if album.lower() == "desconhecido" else album
    opcoes, vistos, log = [], set(), []

    def adicionar(url, fonte, alb="", art="", local=""):
        if not url or url in vistos or len(opcoes) >= limite:
            return
        vistos.add(url)
        item = {"url": url, "fonte": fonte, "album": alb, "artista": art}
        if local:
            item["local"] = local
        opcoes.append(item)

    salva = arquivo_capa_salva(artista, album)
    if salva and salva.exists():
        chave = salva.stem
        adicionar("/capa_salva/%s?t=%d" % (chave, int(salva.stat().st_mtime)),
                  "Salva por você", album, artista, local=chave)

    termo = " ".join(x for x in (artista, album_busca) if x).strip()
    if not termo or len(opcoes) >= limite:
        return opcoes[:limite]

    for pais in ("BR", "US"):
        if len(opcoes) >= limite:
            break
        dados = pedir("https://itunes.apple.com/search",
                      {"term": termo, "entity": "album", "limit": 15, "country": pais},
                      1.2, "iTunes", log)
        candidatos_itunes = []
        for g in dados.get("results", []):
            arte = (g.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
            if not arte or arte in vistos:
                continue
            alb = g.get("collectionName") or ""
            art = g.get("artistName") or ""
            score = ((parecido(album_busca, alb) if album_busca else 0)
                     + (parecido(artista, art) if artista else 0))
            candidatos_itunes.append((-score, arte, alb, art))
        candidatos_itunes.sort(key=lambda x: x[0])
        for _, arte, alb, art in candidatos_itunes:
            adicionar(arte, "iTunes", alb, art)

    if len(opcoes) < limite:
        aspas = lambda s: '"' + s.replace("\\", " ").replace('"', " ") + '"'
        partes = []
        if album_busca:
            partes.append("releasegroup:%s" % aspas(album_busca))
        if artista:
            partes.append("artist:%s" % aspas(artista))
        q = " AND ".join(partes)
        if q:
            dados = pedir("https://musicbrainz.org/ws/2/release-group",
                          {"query": q, "fmt": "json", "limit": 10}, 1.1, "MusicBrainz", log)
            grupos = list(dados.get("release-groups", []))
            grupos.sort(key=lambda rg: -(
                (parecido(album_busca, rg.get("title") or "") if album_busca else 0)
                + (parecido(artista, "".join(c.get("name", "") + c.get("joinphrase", "")
                                             for c in rg.get("artist-credit", []))) if artista else 0)
            ))
            for rg in grupos:
                if len(opcoes) >= limite:
                    break
                rg_id = rg.get("id")
                if not rg_id:
                    continue
                url_caa = "https://coverartarchive.org/release-group/%s/front-500" % rg_id
                if url_caa in vistos or not capa_existe(url_caa):
                    continue
                alb = rg.get("title") or ""
                art = "".join(c.get("name", "") + c.get("joinphrase", "")
                              for c in rg.get("artist-credit", []))
                adicionar(url_caa, "MusicBrainz", alb, art)

    return opcoes[:limite]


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


def montar_ficha(vid, info, pasta, cancelado, prontas, i, tempo_audio, capa_preservada=None):
    """Identifica a musica e baixa a capa. Roda em paralelo com o proximo download."""
    if cancelado.is_set():
        return
    inicio, log = time.time(), []
    achado, titulo, artista = None, info.get("title") or vid, info.get("uploader") or ""
    try:
        achado, (titulo, artista) = identificar(info, log)
    except Exception as e:
        log.append("identificacao falhou: %s" % str(e)[:150])
    dur_yt = int(round(info.get("duration") or 0)) if info.get("duration") else 0
    f = {"id": vid, "v": VERSAO, "titulo": titulo, "artista": artista, "album": info.get("album") or "", "faixa": "",
         "disco": "1", "ano": str(info.get("release_year") or ""), "genero": "", "incluir": True, "certo": False, "capa": False,
         "duracao_yt": dur_yt, "alternativas": [],
         "original": info.get("title") or "", "canal": info.get("uploader") or "", "log": log}
    capas = []
    if achado:
        f.update({k: achado[k] for k in ("titulo", "artista", "album", "ano", "faixa", "disco", "genero", "certo", "alternativas") if k in achado})
        capas = achado["capas"]
    if capa_preservada:
        if "incluir" in capa_preservada:
            f["incluir"] = bool(capa_preservada["incluir"])
        if capa_preservada.get("editado_manual"):
            for k in ("titulo", "artista", "album", "ano", "faixa", "disco", "genero"):
                if k in capa_preservada:
                    f[k] = capa_preservada[k]
            f["editado_manual"] = True
            f["certo"] = bool(capa_preservada.get("certo", f["certo"]))
    f["album"] = f["album"] or "Desconhecido"
    try:
        destino_capa = pasta / (vid + ".jpg")
        if capa_preservada and capa_preservada.get("capa_origem") in ("manual", "escolha") and destino_capa.exists():
            f["capa"] = True
            f["capa_origem"] = capa_preservada["capa_origem"]
            f["capa_manual"] = _eh_capa_manual(capa_preservada)
            f["capa_t"] = int(capa_preservada.get("capa_t") or int(time.time() * 1000))
        elif aplicar_capa_salva(f["artista"], f["album"], destino_capa):
            f["capa"] = True
            f["capa_origem"] = "cache"
            f["capa_t"] = int(time.time() * 1000)
        else:
            f["capa"] = baixar_capa(capas + [info.get("thumbnail") or "", "https://i.ytimg.com/vi/%s/hqdefault.jpg" % vid], destino_capa)
        if not achado and any("falhou" in x for x in log):
            f["v"] = 0   # tenta identificar de novo na proxima vez
        f["tempo"] = {"audio_s": round(tempo_audio, 1), "busca_s": round(time.time() - inicio, 1)}
        salvar_json_atomico(pasta / (vid + ".json"), f)
    except Exception as e:
        log.append("capa/ficha falhou: %s" % str(e)[:150])
    publicar(cancelado, prontas, i, f)


def reaproveitar(salva):
    """Fichas da v7, com edicao manual ou capa manual/escolhida continuam valendo; fichas antigas suspeitas sao reidentificadas."""
    if salva.get("v") == VERSAO:
        return True
    if salva.get("editado_manual") or _eh_capa_manual(salva) or salva.get("capa_origem") == "escolha":
        return True
    if salva.get("v") in (4, 5, 6) and salva.get("certo") and bool(salva.get("genero")):
        alb, tit = salva.get("album") or "", salva.get("titulo") or ""
        if "instrumental" in alb.lower() or _parece_all_caps(alb) or _parece_all_caps(tit):
            return False
        return True
    return False


def baixar_faixa(i, item, total, pasta, cancelado, prontas, falhas, buscas, tarefas):
    """Roda em uma das threads de download; a identificacao segue em outra fila."""
    if cancelado.is_set():
        return
    vid = item["id"]
    ficha, audio = pasta / (vid + ".json"), pasta / (vid + ".m4a")
    salva_antiga = None
    if ficha.exists() and audio.exists():  # ja baixada: retoma de onde parou
        salva = None
        try:
            lida = json.loads(ficha.read_text(encoding="utf-8"))
            if isinstance(lida, dict):
                salva = lida
        except (OSError, ValueError, TypeError):
            salva = None
        if salva is not None:
            salva_antiga = salva
            if reaproveitar(salva):
                if salva.get("capa_origem") not in ("manual", "escolha"):
                    if aplicar_capa_salva(salva.get("artista"), salva.get("album"), pasta / (vid + ".jpg")):
                        salva["capa"] = True
                        salva["capa_origem"] = "cache"
                        salva["capa_t"] = int(time.time() * 1000)
                        try:
                            salvar_json_atomico(ficha, salva)
                        except OSError as e:
                            print("Ficha nao atualizada:", e)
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
        with trava:
            if not cancelado.is_set():
                falhas.append("%s: %s" % (item.get("title") or vid, erro))
        return
    try:
        with trava:
            if cancelado.is_set():
                return
            tarefas.append(buscas.submit(montar_ficha, vid, info, pasta, cancelado, prontas, i, time.time() - inicio, salva_antiga))
    except RuntimeError:
        return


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
                msg_rel = "Não consegui salvar o relatório em %s (%s)." % (SAIDA, str(e)[:120])
                with trava:
                    if not cancelado.is_set():
                        atual = (estado.get("aviso") or "").strip()
                        estado["aviso"] = ("%s %s" % (atual, msg_rel)).strip() if atual else msg_rel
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


def caminho_no_zip(f, num, estrutura, disco=0, multi_disco=False):
    artista, titulo = limpar_nome(f.get("artista")), limpar_nome(f.get("titulo"))
    if multi_disco and disco > 0:
        prefixo = "D%d-%02d - " % (disco, num) if num else "D%d - " % disco
    else:
        prefixo = "%02d - " % num if num else ""
    if estrutura == "tudo_junto":
        return "%s%s - %s" % (prefixo, artista, titulo)
    if estrutura == "artista":
        return "%s/%s%s" % (artista, prefixo, titulo)
    return "%s/%s/%s%s" % (artista, limpar_nome(f.get("album")), prefixo, titulo)


def gerar_zip(pasta, nome, faixas, estrutura="artista_album", saida=None):
    destino = destino_livre(saida or SAIDA, "autoipod - %s" % limpar_nome(nome))
    incluidas = [f for f in faixas if f.get("incluir", True)]
    discos_por_album = {}
    for f in incluidas:
        chave = (norm_busca(f.get("artista")), chave_album(f.get("album")))
        d = _numero_int(f.get("disco"), 0)
        discos_por_album.setdefault(chave, set()).add(d if d > 0 else 1)
    albuns_multi_disco = {k for k, ds in discos_por_album.items() if len(ds) > 1 or any(d > 1 for d in ds)}

    usados, lista = set(), ["#EXTM3U"]
    with zipfile.ZipFile(destino, "w", zipfile.ZIP_STORED) as z:
        for f in incluidas:
            audio, capa = pasta / (f["id"] + ".m4a"), pasta / (f["id"] + ".jpg")
            m = MP4(audio)
            if m.tags is None:
                m.add_tags()
            for atomo, campo in (("\xa9nam", "titulo"), ("\xa9ART", "artista"), ("\xa9alb", "album")):
                val = (f.get(campo) or "").strip()
                if val:
                    m[atomo] = val
                else:
                    m.pop(atomo, None)
            art_val = (f.get("artista") or "").strip()
            if art_val:
                m["aART"] = art_val
            else:
                m.pop("aART", None)
            num = _numero_int(f.get("faixa"), 0)
            if num > 0:
                m["trkn"] = [(num, 0)]
            else:
                m.pop("trkn", None)
            disco = _numero_int(f.get("disco"), 0)
            if disco > 0:
                m["disk"] = [(disco, 0)]
            else:
                m.pop("disk", None)
            ano_val = (f.get("ano") or "").strip()
            if ano_val:
                m["\xa9day"] = ano_val
            else:
                m.pop("\xa9day", None)
            gen_val = (f.get("genero") or "").strip()
            if gen_val:
                m["\xa9gen"] = gen_val
            else:
                m.pop("\xa9gen", None)
            if capa.exists():
                m["covr"] = [MP4Cover(capa.read_bytes(), imageformat=MP4Cover.FORMAT_JPEG)]
            else:
                m.pop("covr", None)
            m.save()
            chave = (norm_busca(f.get("artista")), chave_album(f.get("album")))
            base = caminho_no_zip(f, num, estrutura, disco=disco, multi_disco=chave in albuns_multi_disco)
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


CACHE_ALBUM_V = 2


def _mtime_seguro(p):
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _numero_int(valor, padrao=0):
    m = re.search(r"\d+", str(valor or ""))
    return int(m.group(0)) if m else padrao


def _nome_album_display(contagens):
    """Escolhe o nome mais claro entre variacoes do mesmo album (ex.: prefere com edicao US/UK ou sem lixo)."""
    if not contagens:
        return "Desconhecido"
    itens = []
    for nome, qtd in contagens.items():
        tem_ed = 1 if edicao_album(nome) in ("us", "uk", "jp") else 0
        limpo = 1 if nome == limpar_nome_album(nome) else 0
        itens.append((-qtd, -tem_ed, -limpo, len(nome), nome))
    itens.sort()
    return itens[0][4]


def escanear_biblioteca():
    """Varre os .json com .m4a local em TRABALHO (mais recentes primeiro) e agrupa Artista -> Album."""
    if not TRABALHO.exists():
        return []
    candidatos_json = [
        arq for arq in TRABALHO.rglob("*.json")
        if not any(parte.startswith("tmp-") for parte in arq.parts)
    ]
    candidatos_json.sort(key=_mtime_seguro, reverse=True)

    vistos = set()
    artistas = {}
    for arq in candidatos_json:
        vid = arq.stem
        audio = arq.with_suffix(".m4a")
        if vid in vistos or not audio.exists():
            continue
        try:
            f = json.loads(arq.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(f, dict):
            continue
        fid = (f.get("id") or "").strip()
        if not fid or fid in vistos:
            continue
        vistos.add(vid)
        vistos.add(fid)

        artista = (f.get("artista") or "").strip() or "Desconhecido"
        album = (f.get("album") or "").strip() or "Desconhecido"
        art_k = norm_busca(artista) or "desconhecido"
        alb_k = chave_album(album)
        pl = arq.parent.name
        capa_arq = arq.with_suffix(".jpg")
        capa_t = int(f.get("capa_t") or 0)
        capa_url = ""
        if capa_arq.exists():
            capa_url = "/capa_local/%s/%s" % (quote(pl, safe=""), quote(vid, safe=""))
            if capa_t:
                capa_url += "?t=%d" % capa_t
        if not capa_url:
            salva = arquivo_capa_salva(artista, album)
            if salva and salva.exists():
                capa_url = "/capa_salva/%s" % salva.stem

        grupo_art = artistas.setdefault(art_k, {"artista": artista, "chave": art_k, "albuns": {}})
        grupo_alb = grupo_art["albuns"].setdefault(alb_k, {
            "artista": artista, "album": album, "art_k": art_k, "alb_k": alb_k,
            "sem_album": alb_k == "desconhecido",
            "capa": capa_url, "faixas": [], "_nomes": {},
        })
        grupo_alb["_nomes"][album] = grupo_alb["_nomes"].get(album, 0) + 1
        if not grupo_alb["capa"] and capa_url:
            grupo_alb["capa"] = capa_url
        grupo_alb["faixas"].append({
            "id": fid,
            "titulo": (f.get("titulo") or fid).strip(),
            "artista": artista,
            "album": album,
            "faixa": str(f.get("faixa") or ""),
            "disco": str(f.get("disco") or ""),
            "ano": str(f.get("ano") or ""),
            "genero": str(f.get("genero") or ""),
            "pl": pl,
            "capa": capa_url,
        })

    saida = []
    for art_k in sorted(artistas, key=lambda k: sem_acento(artistas[k]["artista"]).lower()):
        g = artistas[art_k]
        alb_list = []
        for alb_k in sorted(
            g["albuns"],
            key=lambda k: (1 if g["albuns"][k]["sem_album"] else 0, sem_acento(_nome_album_display(g["albuns"][k]["_nomes"])).lower()),
        ):
            alb = g["albuns"][alb_k]
            alb["album"] = _nome_album_display(alb.pop("_nomes"))
            alb["faixas"].sort(key=lambda x: (
                _numero_int(x.get("disco"), 1),
                _numero_int(x.get("faixa"), 9999),
                sem_acento(x["titulo"]).lower(),
            ))
            alb_list.append(alb)
        if alb_list:
            saida.append({"artista": g["artista"], "chave": art_k, "albuns": alb_list})
    return saida


def arquivo_album_cache(artista, album):
    art = norm_busca(artista)
    alb = chave_album(album)
    if not art or not alb or alb == "desconhecido":
        return None
    return pasta_albuns_cache() / nome_chave_seguro(art, alb, ".json")


def _palavras_significativas(texto):
    stop = {"the", "of", "a", "an", "in", "on", "at", "to", "for", "and", "or", "de", "da", "do", "das", "dos", "e", "o"}
    return [w for w in re.findall(r"[a-z0-9]+", sem_acento(texto).lower()) if len(w) >= 2 and w not in stop]


def faixa_ja_existe(faixa_oficial, faixas_locais):
    """Evita falsos verdes: prioriza titulo normalizado + versao; numero/disco so confirma titulo compativel."""
    tit_of_raw = faixa_oficial.get("titulo") or ""
    tit_of = sem_extras(tit_of_raw)
    tit_of_base = base(tit_of_raw)
    ver_of = tipos(tit_of_raw)
    num_of = _numero_int(faixa_oficial.get("numero"), 0)
    disco_of = _numero_int(faixa_oficial.get("disco"), 1)

    # 1. Comparacao forte por titulo (normalizado, sem acento e respeitando live/acustico/remix)
    melhor_loc = None
    melhor_score = 0.0
    for loc in faixas_locais:
        tit_loc_raw = loc.get("titulo") or ""
        tit_loc = sem_extras(tit_loc_raw)
        tit_loc_base = base(tit_loc_raw)
        ver_loc = tipos(tit_loc_raw)
        sim_full = parecido(sem_acento(tit_of), sem_acento(tit_loc))
        sim_base = parecido(sem_acento(tit_of_base), sem_acento(tit_loc_base))
        if ver_of == ver_loc and sim_full >= 0.85 and sim_full > melhor_score:
            melhor_score, melhor_loc = sim_full, loc
        elif num_of and _numero_int(loc.get("faixa"), 0) == num_of:
            disco_loc_raw = loc.get("disco")
            disco_loc = _numero_int(disco_loc_raw, 0)
            # Se o album oficial for disco > 1 e o local nao informar disco, exige match forte de titulo (passo 1)
            disco_compativel = (disco_loc == disco_of) if disco_loc else (disco_of == 1)
            if disco_compativel and max(sim_full, sim_base) >= 0.55 and sim_base > melhor_score:
                melhor_score, melhor_loc = sim_base, loc
    return melhor_loc


def _itunes_buscar_faixas(cid, pais, alb_info, log):
    lookup = pedir("https://itunes.apple.com/lookup",
                   {"id": cid, "entity": "song", "country": pais, "limit": 200},
                   1.2, "iTunes", log)
    faixas_it = []
    for item in lookup.get("results", []):
        if item.get("wrapperType") != "track" or item.get("kind") != "song":
            continue
        dur_ms = item.get("trackTimeMillis") or 0
        faixas_it.append({
            "numero": int(item.get("trackNumber") or (len(faixas_it) + 1)),
            "disco": int(item.get("discNumber") or 1),
            "titulo": sem_extras(item.get("trackName") or ""),
            "duracao": round(dur_ms / 1000) if dur_ms else 0,
            "genero": formatar_genero(item.get("primaryGenreName") or alb_info.get("primaryGenreName")),
        })
    faixas_it.sort(key=lambda x: (x["disco"], x["numero"]))
    return faixas_it


def buscar_tracklist_album(artista, album, locais=None, forcar=False):
    """Consulta tracklist oficial (iTunes Lookup principal, MusicBrainz fallback) com cache local."""
    artista, album = (artista or "").strip(), (album or "").strip()
    if not artista or not album or chave_album(album) == "desconhecido":
        return {"fonte": "", "ano": "", "genero": "", "capa": "", "faixas": [], "sem_album": True}
    arq_cache = arquivo_album_cache(artista, album)
    if not forcar and arq_cache and arq_cache.exists():
        try:
            cache = json.loads(arq_cache.read_text(encoding="utf-8"))
            if isinstance(cache, dict) and cache.get("cache_v") == CACHE_ALBUM_V and cache.get("faixas"):
                return cache
        except Exception:
            pass

    log = []
    resultado = None
    locais = locais or []
    album_limpo = limpar_nome_album(album)
    ed_alvo = edicao_album(album)
    quer_deluxe = bool(re.search(r"\b(?:deluxe|expanded|anniversary|super deluxe|special edition)\b", album, re.I))
    termo = ("%s %s" % (artista, album_limpo)).strip()
    paises = ("US", "BR") if ed_alvo == "us" else (("GB", "US", "BR") if ed_alvo == "uk" else ("BR", "US"))

    # 1. iTunes Search (album) -> iTunes Lookup (id -> song list)
    for pais in paises:
        dados = pedir("https://itunes.apple.com/search",
                      {"term": termo, "entity": "album", "limit": 15, "country": pais},
                      1.2, "iTunes", log)
        candidatos_alb = []
        for g in dados.get("results", []):
            cid = g.get("collectionId")
            if not cid:
                continue
            nome_alb = g.get("collectionName") or ""
            nome_art = g.get("artistName") or ""
            s_alb = parecido(sem_acento(album_limpo), sem_acento(limpar_nome_album(nome_alb)))
            s_art = parecido(sem_acento(artista), sem_acento(nome_art))
            if s_alb < 0.72 or s_art < 0.72:
                continue
            coletanea = bool(COLETANEA.search(nome_alb)) or g.get("collectionArtistName") == "Various Artists"
            ed_cand = edicao_album(nome_alb)
            ed_match = 1 if (ed_alvo and ed_cand == ed_alvo) else 0
            ed_conflito = 1 if (ed_alvo and ed_cand and ed_cand != ed_alvo) else 0
            eh_single = 1 if re.search(r" - (Single|EP)$", nome_alb) else 0
            eh_deluxe = 1 if re.search(r"\b(?:deluxe|expanded|anniversary|super deluxe|special edition)\b", nome_alb, re.I) else 0
            pen_deluxe = 0 if eh_deluxe == (1 if quer_deluxe else 0) else 1
            data = (g.get("releaseDate") or "9999")[:10]
            ordem = (coletanea, ed_conflito, -ed_match, eh_single, pen_deluxe, round(-(s_alb + s_art), 2), data)
            candidatos_alb.append((ordem, g))
        candidatos_alb.sort(key=lambda x: x[0])
        if not candidatos_alb:
            continue

        # Em caso de empate/edicoes proximas (ex.: Aftermath US vs UK), desempata olhando quais faixas locais batem
        topo_ref = candidatos_alb[0][0]
        testar = [candidatos_alb[0][1]]
        if locais and len(candidatos_alb) > 1:
            for ord_c, g_c in candidatos_alb[1:4]:
                if ord_c[:4] == topo_ref[:4] and abs(ord_c[5] - topo_ref[5]) <= 0.15:
                    testar.append(g_c)
        melhor_res = None
        for alb_info in testar:
            faixas_it = _itunes_buscar_faixas(alb_info["collectionId"], pais, alb_info, log)
            if not faixas_it:
                continue
            hits = sum(1 for t in faixas_it if faixa_ja_existe(t, locais)) if locais else 0
            arte = (alb_info.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
            cand_res = (
                -hits,
                0 if (ed_alvo and edicao_album(alb_info.get("collectionName") or "") == ed_alvo) else 1,
                {
                    "cache_v": CACHE_ALBUM_V,
                    "fonte": "iTunes",
                    "cid": alb_info["collectionId"],
                    "album": alb_info.get("collectionName") or album,
                    "artista": alb_info.get("artistName") or artista,
                    "ano": (alb_info.get("releaseDate") or "")[:4],
                    "genero": formatar_genero(alb_info.get("primaryGenreName")),
                    "capa": arte,
                    "faixas": faixas_it,
                },
            )
            if melhor_res is None or cand_res[:2] < melhor_res[:2]:
                melhor_res = cand_res
        if melhor_res:
            resultado = melhor_res[2]
            break

    # 2. Fallback: MusicBrainz release-group -> release mais confiavel (Official + edicao/data)
    if not resultado:
        aspas = lambda s: '"' + s.replace("\\", " ").replace('"', " ") + '"'
        q = "releasegroup:%s AND artist:%s" % (aspas(album_limpo), aspas(artista))
        dados_mb = pedir("https://musicbrainz.org/ws/2/release-group",
                         {"query": q, "fmt": "json", "limit": 8}, 1.1, "MusicBrainz", log)
        grupos = list(dados_mb.get("release-groups", []))
        grupos_filtrados = []
        for rg in grupos:
            s_alb = parecido(sem_acento(album_limpo), sem_acento(limpar_nome_album(rg.get("title") or "")))
            nome_art = "".join(c.get("name", "") + c.get("joinphrase", "") for c in rg.get("artist-credit", []))
            s_art = parecido(sem_acento(artista), sem_acento(nome_art))
            if s_alb >= 0.72 and s_art >= 0.72:
                coletanea = "Compilation" in (rg.get("secondary-types") or [])
                grupos_filtrados.append(((coletanea, rg.get("primary-type") != "Album", -(s_alb + s_art)), rg))
        grupos_filtrados.sort(key=lambda x: x[0])

        pais_mb = {"us": "US", "uk": "GB", "jp": "JP", "br": "BR"}.get(ed_alvo, "")
        for _, rg in grupos_filtrados[:2]:
            rg_id = rg.get("id")
            if not rg_id:
                continue
            det = pedir("https://musicbrainz.org/ws/2/release-group/%s" % rg_id,
                        {"inc": "releases+genres+tags", "fmt": "json"}, 1.1, "MusicBrainz", log)
            releases = list(det.get("releases") or [])
            if not releases:
                continue
            releases.sort(key=lambda r: (
                r.get("status") != "Official",
                0 if (pais_mb and (r.get("country") or "").upper() == pais_mb) else 1,
                r.get("date") or "9999",
            ))
            gen_mb = escolher_genero_mb(det.get("genres"), det.get("tags"))
            melhor_mb = None
            for rel in releases[:2]:
                rel_id = rel.get("id")
                if not rel_id:
                    continue
                rec = pedir("https://musicbrainz.org/ws/2/release/%s" % rel_id,
                            {"inc": "recordings", "fmt": "json"}, 1.1, "MusicBrainz", log)
                faixas_mb = []
                for d_idx, disco in enumerate(rec.get("media", []), 1):
                    for pos_idx, t in enumerate(disco.get("tracks", []), 1):
                        dur_ms = t.get("length") or (t.get("recording") or {}).get("length") or 0
                        num = _numero_int(t.get("position"), pos_idx)
                        faixas_mb.append({
                            "numero": num,
                            "disco": d_idx,
                            "titulo": sem_extras(t.get("title") or ""),
                            "duracao": round(dur_ms / 1000) if dur_ms else 0,
                            "genero": gen_mb,
                        })
                if not faixas_mb:
                    continue
                hits = sum(1 for t in faixas_mb if faixa_ja_existe(t, locais)) if locais else 0
                cand_mb = (-hits, {
                    "cache_v": CACHE_ALBUM_V,
                    "fonte": "MusicBrainz",
                    "album": rg.get("title") or album,
                    "artista": artista,
                    "ano": (rg.get("first-release-date") or "")[:4],
                    "genero": gen_mb,
                    "capa": "https://coverartarchive.org/release-group/%s/front-500" % rg_id,
                    "faixas": faixas_mb,
                })
                if melhor_mb is None or cand_mb[0] < melhor_mb[0]:
                    melhor_mb = cand_mb
                if not locais or hits == len(locais):
                    break
            if melhor_mb:
                resultado = melhor_mb[1]
                break

    if resultado and arq_cache:
        try:
            salvar_json_atomico(arq_cache, resultado, indent=1)
        except OSError:
            pass
    return resultado or {"fonte": "", "ano": "", "genero": "", "capa": "", "faixas": []}


def buscar_no_youtube(consulta):
    """Busca ate 5 resultados no YouTube via ytsearch5 (sem repetir updateYoutubeDL no Android)."""
    alvo = "ytsearch5:" + consulta
    if Ponte:
        fn = getattr(Ponte, "buscar", None) or Ponte.listar
        info = ler_json(fn(alvo))
    else:
        with yt_dlp.YoutubeDL(opcoes_ydl(extract_flat="in_playlist")) as y:
            info = y.extract_info(alvo, download=False)
    return [e for e in (info.get("entries") or []) if e and e.get("id")]


def _duracao_compativel(dur, duracao_alvo):
    if not duracao_alvo or not dur:
        return True
    if duracao_alvo >= 60:
        min_d = max(duracao_alvo * 0.72, duracao_alvo - 45)
    else:
        min_d = duracao_alvo * 0.6
    max_d = max(duracao_alvo + 65, duracao_alvo * 1.25)
    if duracao_alvo < 420:
        max_d = min(max_d, 600)
    return min_d <= dur <= max_d


def _titulo_youtube_confere(titulo_yt, titulo_alvo):
    alvo_base = base(titulo_alvo)
    alvo_n = norm_busca(alvo_base)
    if not alvo_n:
        return True
    yt_limpo = limpar_titulo(titulo_yt)
    yt_n = norm_busca(yt_limpo)
    if len(alvo_n) >= 3 and alvo_n in yt_n:
        return True
    for parte in re.split(r"\s*[-–—|/]\s*", yt_limpo):
        if parecido(sem_acento(alvo_base), sem_acento(base(parte))) >= 0.78:
            return True
    palavras_alvo = _palavras_significativas(alvo_base)
    if palavras_alvo:
        palavras_yt = set(_palavras_significativas(yt_limpo))
        achadas = sum(1 for w in palavras_alvo if w in palavras_yt)
        if len(palavras_alvo) == 1:
            return achadas == 1
        return (achadas / len(palavras_alvo)) >= 0.75
    return parecido(sem_acento(alvo_base), sem_acento(yt_limpo)) >= 0.78


def ranquear_videos(entradas, duracao_alvo, titulo_alvo="", artista_alvo="", vids_usados=None):
    """Filtra por titulo, artista, duracao e tipo de video; devolve lista ordenada do melhor para o pior."""
    vids_usados = vids_usados or set()
    quer_versao = pedida(titulo_alvo)
    quer_inst = bool(re.search(r"\binstrumental\b", titulo_alvo or "", re.I))
    art_n = norm_busca(artista_alvo)
    art_palavras = _palavras_significativas(artista_alvo)
    ranqueados = []

    for e in entradas:
        vid = e.get("id")
        if not vid or vid in vids_usados:
            continue
        tit = e.get("title") or ""
        canal = e.get("channel") or e.get("uploader") or ""
        canal_limpo = re.sub(r"\s*-\s*Topic$", "", canal, flags=re.I)
        dur = e.get("duration")

        # 1. Rejeicoes imediatas: albuns completos, playlists, compilacoes, previews/tutoriais
        if re.search(r"\b(full album|[aá]lbum completo|playlist|compilation|mixtape|megamix|non[- ]?stop|"
                     r"1 hour|2 hours|3 hours|todos os sucessos|karaoke|reaction|tutorial|lesson|"
                     r"drum cover|guitar cover|piano cover|bass cover)\b", tit, re.I):
            continue

        # 2. Exige correspondencia real de titulo com a faixa buscada
        if titulo_alvo and not _titulo_youtube_confere(tit, titulo_alvo):
            continue

        # 3. Filtro rigoroso de duracao (quando duration=None, rejeita termos suspeitos e penaliza forte)
        pen = 0
        if duracao_alvo:
            if dur is None or dur == 0:
                if re.search(r"\b(extended|long version|10\s*min|full|compilation|medley|mix)\b", tit, re.I):
                    continue
                pen += 65
            else:
                if not _duracao_compativel(dur, duracao_alvo):
                    continue
                pen += abs(dur - duracao_alvo)
        else:
            pen += 25

        # 4. Verifica artista no titulo ou canal (bonus para Topic oficial, penalidade se artista diferente)
        if art_n:
            texto_art = norm_busca(tit + " " + canal_limpo)
            palavras_ctx = set(_palavras_significativas(tit + " " + canal_limpo))
            bate_art = (
                (len(art_n) >= 3 and art_n in texto_art)
                or (art_palavras and (sum(1 for w in art_palavras if w in palavras_ctx) / len(art_palavras)) >= 0.75)
                or parecido(sem_acento(artista_alvo), sem_acento(canal_limpo)) >= 0.75
            )
            if bate_art:
                if re.search(r"\s-\sTopic$", canal, re.I):
                    pen -= 15
            else:
                pen += 75

        # 5. Penaliza versoes nao pedidas (ao vivo, acustico, remix, cover, slowed, instrumental)
        tem_v = tipos(tit)
        for tv in ("live", "acustico", "remix"):
            if tv in tem_v and tv not in quer_versao:
                pen += 55
        if re.search(r"\b(cover|slowed|reverb|nightcore|8d|bass boosted)\b", tit, re.I):
            pen += 90
        if not quer_inst and re.search(r"\binstrumental\b", tit, re.I):
            pen += 90
        if re.search(r"\b(lyric|lyrics|letra)\b", tit, re.I):
            pen += 5

        ranqueados.append((pen, e))

    ranqueados.sort(key=lambda x: x[0])
    return [e for _, e in ranqueados]


def escolher_melhor_video(entradas, duracao_alvo, titulo_alvo="", artista_alvo="", vids_usados=None):
    """Devolve o melhor resultado do YouTube para a faixa faltante, ou None."""
    lista = ranquear_videos(entradas, duracao_alvo, titulo_alvo, artista_alvo, vids_usados)
    return lista[0] if lista else None


def processar_faltantes(artista, album, ano, genero, capa_url, alvos, cancelado):
    """Baixa as faixas douradas selecionadas e manda direto para revisao com borda laranja."""
    prontas, falhas, vids_usados, comeco = {}, [], set(), time.time()
    pasta = TRABALHO / limpar_nome("galeria_" + nome_chave_seguro(norm_busca(artista), norm_busca(album), ""))
    pasta.mkdir(parents=True, exist_ok=True)
    marcar(cancelado, msg="Buscando faixas faltantes de %s..." % album, faixas=[], falhas=falhas,
           zip="", aviso="", total=len(alvos), duracao="", pasta=pasta, nome=album)
    try:
        for i, alvo in enumerate(alvos, 1):
            if cancelado.is_set():
                return
            tit_alvo = (alvo.get("titulo") or "").strip()
            dur_alvo = _numero_int(alvo.get("duracao"), 0)
            num_alvo = str(alvo.get("numero") or "")
            disco_alvo = str(_numero_int(alvo.get("disco"), 1))
            gen_alvo = (alvo.get("genero") or genero or "").strip()
            consulta = "%s - %s" % (artista, tit_alvo)
            marcar(cancelado, msg="Buscando no YouTube (%d/%d): %s" % (i, len(alvos), tit_alvo))
            try:
                entradas = buscar_no_youtube(consulta)
                candidatos_yt = ranquear_videos(entradas, dur_alvo, tit_alvo, artista, vids_usados)
                if not candidatos_yt:
                    with trava:
                        if not cancelado.is_set():
                            falhas.append("%s: nenhum vídeo compatível encontrado." % tit_alvo)
                    continue

                escolhido, info = None, None
                ultimo_erro = ""
                for cand in candidatos_yt[:3]:
                    if cancelado.is_set():
                        return
                    vid = cand["id"]
                    audio = pasta / (vid + ".m4a")
                    # Se --flat-playlist omitiu duration, confere a duracao real antes de baixar o arquivo
                    if dur_alvo and not cand.get("duration") and not audio.exists():
                        try:
                            meta = obter_video(vid, pasta, False) or {}
                            if cancelado.is_set():
                                return
                            dur_real = meta.get("duration")
                            if dur_real and not _duracao_compativel(dur_real, dur_alvo):
                                ultimo_erro = "duração real incompatível (%ds)" % int(dur_real)
                                continue
                        except Exception as e_meta:
                            if cancelado.is_set():
                                return
                            ultimo_erro = resumo_erro(e_meta)
                            continue
                    marcar(cancelado, msg="Baixando (%d/%d): %s" % (i, len(alvos), cand.get("title") or tit_alvo))
                    try:
                        info_cand = baixar_audio(vid, pasta, audio, cancelado) if not audio.exists() else {"title": cand.get("title") or tit_alvo}
                        if cancelado.is_set():
                            return
                        if audio.exists():
                            escolhido, info = cand, (info_cand or {})
                            break
                        ultimo_erro = "arquivo M4A não foi criado"
                    except Exception as e_dl:
                        if cancelado.is_set():
                            return
                        ultimo_erro = resumo_erro(e_dl)

                if cancelado.is_set():
                    return
                if not escolhido:
                    with trava:
                        if not cancelado.is_set():
                            falhas.append("%s: %s" % (tit_alvo, ultimo_erro or "nenhum vídeo pôde ser baixado."))
                    continue

                vid = escolhido["id"]
                vids_usados.add(vid)
                destino_capa = pasta / (vid + ".jpg")
                tem_capa, origem_capa = False, ""
                if aplicar_capa_salva(artista, album, destino_capa):
                    tem_capa, origem_capa = True, "cache"
                else:
                    urls_c = [u for u in (capa_url, info.get("thumbnail") or "", "https://i.ytimg.com/vi/%s/hqdefault.jpg" % vid) if u]
                    tem_capa = baixar_capa(urls_c, destino_capa)
                f = {
                    "id": vid, "v": VERSAO,
                    "titulo": tit_alvo, "artista": artista, "album": album,
                    "faixa": num_alvo, "disco": disco_alvo, "ano": ano, "genero": gen_alvo,
                    "incluir": True,
                    "duracao_yt": int(round(info.get("duration") or dur_alvo or 0)),
                    "alternativas": [],
                    "certo": False,  # obrigatorio revisar com borda laranja
                    "capa": tem_capa,
                    "capa_origem": origem_capa,
                    "capa_t": int(time.time() * 1000) if tem_capa else 0,
                    "original": info.get("title") or escolhido.get("title") or consulta,
                    "canal": info.get("uploader") or escolhido.get("uploader") or "",
                    "log": ["baixado pela galeria (filtro duracao=%ds)" % dur_alvo],
                }
                if cancelado.is_set():
                    return
                salvar_json_atomico(pasta / (vid + ".json"), f)
                publicar(cancelado, prontas, i, f)
            except Exception as e:
                if cancelado.is_set():
                    return
                with trava:
                    if not cancelado.is_set():
                        falhas.append("%s: %s" % (tit_alvo, resumo_erro(e)))
        if cancelado.is_set():
            return
        if not prontas:
            marcar(cancelado, fase="erro", msg="Nenhuma faixa faltante pôde ser baixada.")
            return
        minutos, segundos = divmod(int(time.time() - comeco), 60)
        marcar(cancelado, fase="revisar", msg="", duracao="%d min %02d s" % (minutos, segundos))
    except Exception as e:
        marcar(cancelado, fase="erro", msg=resumo_erro(e))


PAGINA = """<!doctype html><html lang=pt-BR><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
{% if e.fase == 'baixando' %}<meta http-equiv=refresh content=3>{% endif %}<title>autoipod</title>
<style>body{font-family:sans-serif;margin:16px;max-width:600px}input,button{font-size:16px;padding:8px;box-sizing:border-box}
input[type=text],input[type=url],button{width:100%;margin:3px 0}.f{border:1px solid #aaa;border-radius:8px;padding:8px;margin:10px 0}
.d{border-color:#d80;border-width:3px}img{width:90px}.p{display:flex;gap:8px;margin:6px 0}.p img{width:48px;height:48px}select,input[type=number]{font-size:16px;padding:8px}
a.b{display:block;border:1px solid #888;border-radius:6px;padding:8px;text-align:center;margin:6px 0;color:inherit;text-decoration:none}
.topo{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.capa-box{display:flex;flex-direction:column;align-items:center;gap:6px;flex:0 0 auto}
.topo img{width:90px;height:90px;object-fit:cover;border-radius:6px;display:block}
.sem-capa{width:90px;height:90px;border:1px dashed #999;border-radius:6px;display:flex;align-items:center;justify-content:center;font-size:12px;color:#777;text-align:center;box-sizing:border-box}
a.g{display:inline-flex;align-items:center;gap:4px;border:1px solid #888;border-radius:6px;padding:6px 10px;color:inherit;text-decoration:none;font-size:14px;white-space:nowrap}
a.g.duv{background:#d80;border-color:#d80;color:#000;font-weight:bold}
button.btn-mini{width:auto;font-size:13px;padding:6px 9px;margin:2px 0;border:1px solid #888;border-radius:6px;background:rgba(127,127,127,.1);color:inherit;cursor:pointer}
.painel-capa{border:1px solid #999;border-radius:6px;padding:8px;margin:8px 0;background:rgba(127,127,127,.08)}
.busca-row{display:flex;gap:6px;align-items:stretch}
.busca-row input[type=text]{flex:1;width:auto;min-width:0;margin:0;font-size:15px}
.busca-row button{width:auto;white-space:nowrap;margin:0}
.msg-capa{font-size:13px;margin:6px 0;min-height:1em}
.grid-capas{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;width:100%;box-sizing:border-box;align-items:start;margin:8px 0}
button.capa-opt{width:100%;height:auto;min-width:0;min-height:0;overflow:hidden;margin:0;padding:4px;border:1px solid #888;border-radius:6px;background:rgba(127,127,127,.06);color:inherit;text-align:left;cursor:pointer;display:flex;flex-direction:column;justify-content:flex-start;align-items:stretch;gap:3px;box-sizing:border-box}
.capa-opt img{width:100%;height:auto;aspect-ratio:1/1;object-fit:cover;border-radius:4px;display:block;flex:0 0 auto}
.capa-opt small{font-size:11px;line-height:1.2;display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;width:100%;min-width:0;box-sizing:border-box}
label.btn-upload{position:relative;display:block;border:1px dashed #888;border-radius:6px;padding:8px;text-align:center;font-size:14px;margin-top:6px;cursor:pointer}
label.btn-upload input[type=file]{position:absolute;width:1px;height:1px;opacity:0;overflow:hidden;pointer-events:none}
#crop-modal{position:fixed;inset:0;background:rgba(0,0,0,.92);color:#fff;z-index:999;display:none;flex-direction:column;align-items:center;justify-content:center;padding:16px;box-sizing:border-box;gap:10px}
#crop-modal h3{margin:0;font-size:18px;text-align:center}
#crop-canvas{width:min(88vw,340px);height:min(88vw,340px);border:2px solid #fff;border-radius:6px;touch-action:none;background:#000;cursor:grab;display:block}
#crop-controls{width:min(88vw,340px);display:flex;align-items:center;gap:10px;font-size:14px}
#crop-zoom{flex:1;padding:0}
#crop-msg{font-size:13px;color:#ffb4a2;min-height:1.2em;text-align:center}
.crop-acoes{width:min(88vw,340px);display:flex;gap:8px}
.crop-acoes button{flex:1;margin:0;border-radius:6px;border:1px solid #888;font-size:15px}
#crop-aplicar{background:#d80;border-color:#d80;color:#000;font-weight:bold}
#crop-cancelar{background:#333;color:#fff}
.capa-wrap{position:relative;width:90px;height:90px;margin:6px 8px 6px 8px;overflow:visible}
.x-excluido{display:none;position:absolute;inset:-8px;width:calc(100% + 16px);height:calc(100% + 16px);pointer-events:none;z-index:4;filter:drop-shadow(0 2px 3px rgba(0,0,0,.45))}
.f.excluida{background:rgba(229,37,33,.04)}
.f.excluida .x-excluido{display:block}
.f.excluida .capa-wrap img,.f.excluida .sem-capa{opacity:.4;filter:grayscale(.7)}
.incluir-top{flex:1;min-width:0;display:flex;flex-direction:column;align-items:center;justify-content:flex-start;gap:8px;padding-top:8px;text-align:center;font-size:13px;line-height:1.15;font-weight:bold;cursor:pointer;user-select:none}
.incluir-top input.chk-incluir{width:32px;height:32px;margin:0;accent-color:#1b8a3b;cursor:pointer}
.galeria{margin-top:14px}
.galeria h3{margin:10px 0 6px}
.galeria details{border:1px solid #999;border-radius:8px;padding:6px 8px;margin:8px 0}
.galeria summary{font-weight:bold;font-size:15px;cursor:pointer;padding:4px 0}
.alb-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-top:8px}
a.alb-card{display:flex;flex-direction:column;gap:4px;border:1px solid #888;border-radius:6px;padding:6px;color:inherit;text-decoration:none;min-width:0;box-sizing:border-box}
.alb-card img{width:100%;aspect-ratio:1/1;object-fit:cover;border-radius:4px;display:block}
.alb-sem{width:100%;aspect-ratio:1/1;border:1px dashed #999;border-radius:4px;display:flex;align-items:center;justify-content:center;font-size:12px;color:#777;text-align:center;padding:4px;box-sizing:border-box}
.alb-card b{font-size:13px;line-height:1.2;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.alb-card small{font-size:11px;opacity:.75}
.alt-box{margin:6px 0;border:1px solid #999;border-radius:6px;padding:4px 8px;background:rgba(127,127,127,.06)}
.alt-box summary{cursor:pointer;font-size:13px;font-weight:bold;padding:3px 0}
.alt-top-chk{display:flex;align-items:center;gap:6px;font-size:12px;padding:4px 0 6px;cursor:pointer}
.alt-item{display:flex;gap:8px;align-items:center;border-top:1px solid rgba(127,127,127,.25);padding:6px 0;font-size:12px}
.alt-item img{width:44px;height:44px;object-fit:cover;border-radius:4px;flex:0 0 44px;background:#eee}
.alt-ph{width:44px;height:44px;border-radius:4px;border:1px dashed #999;display:flex;align-items:center;justify-content:center;font-size:16px;color:#888;flex:0 0 44px;box-sizing:border-box}
.alt-info{flex:1;min-width:0;line-height:1.3}
.alt-usar{flex:0 0 auto;width:auto;margin:0;padding:6px 10px;font-size:12px;white-space:nowrap}
.badge{display:inline-block;padding:1px 5px;border-radius:4px;font-size:10px;border:1px solid #888;margin:2px 3px 0 0}
.badge.warn{border-color:#d80;color:#a50;font-weight:bold}
.ac-wrap{position:relative}
.ac-drop{border:1px solid #666;border-radius:6px;background:#fff;color:#111;margin:2px 0 6px;box-shadow:0 3px 10px rgba(0,0,0,.18);overflow:hidden;font-size:13px}
.ac-head{display:flex;flex-wrap:wrap;gap:8px;padding:5px 8px;background:#f0f0f0;border-bottom:1px solid #ccc;font-size:12px}
.ac-opt{display:flex;align-items:center;gap:8px;width:100%;text-align:left;border:0;border-bottom:1px solid #eee;border-radius:0;background:transparent;color:#111;padding:7px 8px;margin:0;font-size:13px;cursor:pointer}
.ac-opt:last-child{border-bottom:0}
.ac-opt:active,.ac-opt:hover{background:#fff3e0}
.ac-thumb{width:32px;height:32px;object-fit:cover;border-radius:3px;flex:0 0 32px;background:#eee;display:block}
.ac-thumb-ph{width:32px;height:32px;border-radius:3px;border:1px dashed #ccc;display:flex;align-items:center;justify-content:center;font-size:12px;color:#999;flex:0 0 32px;box-sizing:border-box}
.ac-body{flex:1;min-width:0}
.ac-opt small{display:block;opacity:.72;font-size:11px}
.ac-badges{margin-top:2px}
.ac-msg{padding:5px 8px;font-size:12px;opacity:.75;border-top:1px solid #eee}
.undo-bar,.lote-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px;padding:6px 8px;border-radius:6px;margin:6px 0;font-size:13px;background:rgba(216,136,0,.14);border:1px solid #d80}
.lote-bar{background:rgba(27,138,59,.1);border-color:#1b8a3b}</style>
<h1>autoipod</h1>
{% if e.fase == 'baixando' %}<p>{{e.msg}}</p><p>Baixando em segundo plano...</p>
<form method=post action=/cancelar><button>Cancelar download</button></form>
{% if e.faixas %}<p>Concluídas: {{e.faixas|length}} de {{e.total}}</p>
{% for f in e.faixas|reverse %}<div class=p>{% if f.capa %}<img src="/capa/{{f.id}}{{'?t=' ~ f.get('capa_t') if f.get('capa_t') else ''}}">{% endif %}
<span><b>{{f.titulo}}</b><br>{{f.artista}} · {{f.album}}</span></div>{% endfor %}{% endif %}{% endif %}
{% if e.aviso %}<p><small>{{e.aviso}}</small></p>{% endif %}
{% if e.fase == 'erro' %}<p><b>Erro:</b> {{e.msg}}</p>{% endif %}
{% if e.fase == 'pronto' %}<p><b>Pronto!</b> Salvo em: {{e.zip}}</p>{% endif %}
{% if e.falhas %}<p><b>Não baixaram:</b></p><ul>{% for x in e.falhas %}<li>{{x}}</li>{% endfor %}</ul>{% endif %}
{% if e.fase in ('parado','erro','pronto') %}<a class=b href=/config>⚙️ Configurações</a>{% endif %}
{% if e.fase in ('parado','erro','pronto') or (e.fase == 'revisar' and request.args.get('url')) %}<form method=post action=/baixar>
<input type=url name=url value="{{request.args.get('url','')}}" placeholder="Cole o link da playlist" required><button>Baixar</button></form>{% endif %}
{% if e.fase in ('parado','erro','pronto') %}<div class="galeria">
<h3>📚 Minha Biblioteca</h3>
<p id="msg-galeria" style="display:none;font-size:13px"><small>Abrindo álbum e verificando faixas...</small></p>
{% if biblioteca %}{% for art in biblioteca %}<details><summary>{{art.artista}} ({{art.albuns|length}} {% if art.albuns|length == 1 %}álbum{% else %}álbuns{% endif %})</summary>
<div class="alb-grid">{% for alb in art.albuns %}
<a class="alb-card" href="/album?artista={{alb.artista|urlencode}}&album={{alb.album|urlencode}}" onclick="var m=document.getElementById('msg-galeria');if(m)m.style.display='block'">
{% if alb.capa %}<img src="{{alb.capa}}" alt="{{alb.album}}" loading="lazy">{% else %}<div class="alb-sem">Sem capa</div>{% endif %}
<b>{{"Álbum não identificado" if alb.sem_album else alb.album}}</b><small>{{alb.faixas|length}} {% if alb.faixas|length == 1 %}música{% else %}músicas{% endif %}</small></a>
{% endfor %}</div></details>{% endfor %}{% else %}<p><small>Nenhuma música baixada ainda. Cole um link acima para começar.</small></p>{% endif %}
</div>{% endif %}
{% if e.fase == 'revisar' %}<form method=post action=/voltar><button>← Voltar / Nova playlist</button></form>
<p>Confira os dados. Borda laranja = sem certeza.</p>{% if e.duracao %}<p><small>Concluído em {{e.duracao}}</small></p>{% endif %}<form method=post action=/zip>
{% for f in e.faixas %}<div class="f {{'' if f.certo else 'd'}}{{'' if f.get('incluir', True) else ' excluida'}}" data-vid="{{f.id}}" data-capa-manual="{{'1' if (f.get('capa_manual') or f.get('capa_origem') == 'manual') else '0'}}">
<div class="topo">
<div class="capa-box">
<div class="capa-wrap">
<img id="capa-{{f.id}}" {% if f.capa %}src="/capa/{{f.id}}{{'?t=' ~ f.get('capa_t') if f.get('capa_t') else ''}}"{% endif %} alt="Capa" style="{{'' if f.capa else 'display:none'}}">
{% if not f.capa %}<div id="semcapa-{{f.id}}" class="sem-capa">Sem capa</div>{% endif %}
<svg class="x-excluido" viewBox="0 0 100 100" aria-hidden="true"><line x1="10" y1="10" x2="90" y2="90" stroke="rgba(255,255,255,.9)" stroke-width="16" stroke-linecap="round"/><line x1="90" y1="10" x2="10" y2="90" stroke="rgba(255,255,255,.9)" stroke-width="16" stroke-linecap="round"/><line x1="10" y1="10" x2="90" y2="90" stroke="#e52521" stroke-width="11" stroke-linecap="round"/><line x1="90" y1="10" x2="10" y2="90" stroke="#e52521" stroke-width="11" stroke-linecap="round"/></svg>
</div>
<button type="button" class="btn-mini" data-acao="painel" data-vid="{{f.id}}">✏️ Trocar capa</button>
</div>
<label class="incluir-top"><span>Incluir música</span><input type="checkbox" class="chk-incluir" name="usar{{loop.index0}}" data-vid="{{f.id}}" {% if f.get('incluir', True) %}checked{% endif %}></label>
<a class="g {{'' if f.certo else 'duv'}}" id="google-{{f.id}}" href="https://www.google.com/search?q={{ (f.get('titulo','') + ' ' + f.get('artista','') + ' album') | urlencode }}">🔍 Google</a>
</div>
<div id="painel-capa-{{f.id}}" class="painel-capa" style="display:none">
<div class="busca-row">
<input type="text" id="busca-album-{{f.id}}" value="{{'' if f.album == 'Desconhecido' else f.album}}" placeholder="Nome do álbum" enterkeyhint="search" data-vid="{{f.id}}">
<button type="button" class="btn-mini" data-acao="buscar" data-vid="{{f.id}}">Buscar capas</button>
</div>
<div id="msg-capa-{{f.id}}" class="msg-capa"></div>
<div id="grid-capas-{{f.id}}" class="grid-capas"></div>
<label class="btn-upload">Não encontrei — enviar e recortar foto<input type="file" accept="image/*" data-vid="{{f.id}}"></label>
</div>
<div id="undo-{{f.id}}" class="undo-bar" style="display:none"><span class="undo-msg"></span><button type="button" class="btn-mini" data-acao="desfazer" data-vid="{{f.id}}">Desfazer</button></div>
<div id="lote-{{f.id}}" class="lote-bar" style="display:none"><span class="lote-msg"></span><span><button type="button" class="btn-mini" data-acao="lote-sim" data-vid="{{f.id}}">Aplicar em todas</button> <button type="button" class="btn-mini" data-acao="lote-nao" data-vid="{{f.id}}">Ignorar</button></span></div>
<p><small>No YouTube: {{f.original}}</small></p>
<audio controls preload="none" src="/audio/{{f.id}}" style="width:100%;margin:6px 0"></audio>
{% if f.get('alternativas') %}<details class="alt-box"><summary>Outras versões ({{f.get('alternativas')|length}})</summary>
<label class="alt-top-chk"><input type="checkbox" class="alt-capa-global" {% if not (f.get('capa_manual') or f.get('capa_origem') == 'manual') %}checked{% endif %}> Trocar capa também</label>
{% set dyt = f.get('duracao_yt', 0) %}{% for alt in f.get('alternativas') %}
<div class="alt-item" data-alt='{{alt|tojson}}'>
{% if alt.get('capa') %}<img src="{{alt.capa}}" alt="" loading="lazy" onerror="var p=document.createElement('div');p.className='alt-ph';p.textContent='♪';this.replaceWith(p)">{% else %}<div class="alt-ph">♪</div>{% endif %}
<div class="alt-info"><b>{{alt.get('titulo','')}}</b> · {{alt.get('artista','')}}<br>{{alt.get('album','')}}{% if alt.get('ano') %} ({{alt.ano}}){% endif %}{% if alt.get('disco') and alt.disco != '1' %} · D{{alt.disco}}{% endif %}{% if alt.get('faixa') %} · #{{alt.faixa}}{% endif %}<br>
<span class="badge">{{alt.get('fonte','')}}</span>{% if alt.get('badges') %}{% for bg in alt.get('badges') %}<span class="badge {{'warn' if bg != 'Remaster' else ''}}">{{bg}}</span>{% endfor %}{% else %}{% if alt.get('coletanea') %}<span class="badge warn">Coletânea</span>{% endif %}{% if alt.get('versao') %}<span class="badge warn">Versão</span>{% endif %}{% endif %}{% if alt.get('duracao') and dyt %}{% set df = alt.duracao - dyt %}<span class="badge {{'warn' if (df|abs) >= 15 else ''}}">{{'%+ds'|format(df) if df else '0s'}}</span>{% endif %}
</div><button type="button" class="btn-mini alt-usar" data-acao="usar-alt" data-vid="{{f.id}}">Usar</button></div>{% endfor %}</details>{% endif %}
{% for k,r in [('titulo','Título'),('artista','Artista'),('album','Álbum'),('genero','Gênero'),('faixa','Nº da faixa'),('disco','Disco'),('ano','Ano')] %}
<div{% if k in ('titulo','artista','album','genero') %} class="ac-wrap"{% endif %}>{{r}}<input type=text name="{{k}}_{{f.id}}" value="{{f.get(k, '')}}" autocomplete="off" {% if k in ('titulo','artista') %}data-google="{{f.id}}"{% endif %} {% if k in ('titulo','artista','album','genero') %}data-ac="{{k}}" data-vid="{{f.id}}"{% endif %}></div>{% endfor %}
</div>{% endfor %}<button>Gerar ZIP</button></form>
<div id="crop-modal" role="dialog" aria-modal="true" aria-label="Recortar capa">
<h3>Recortar capa (1:1)</h3>
<small>Arraste a imagem para enquadrar</small>
<canvas id="crop-canvas" width="500" height="500"></canvas>
<div id="crop-controls"><label for="crop-zoom">Zoom</label><input type="range" id="crop-zoom" min="1" max="4" step="0.02" value="1"></div>
<div id="crop-msg"></div>
<div class="crop-acoes"><button type="button" id="crop-cancelar">Cancelar</button><button type="button" id="crop-aplicar">Aplicar recorte</button></div>
</div>
<script>
document.addEventListener('play',function(ev){document.querySelectorAll('audio').forEach(function(a){if(a!==ev.target)a.pause()})},true);
(function(){
  function campo(nome,vid){return document.querySelector('[name="'+nome+'_'+vid+'"]');}
  function msgCapa(vid,txt){var el=document.getElementById('msg-capa-'+vid);if(el)el.textContent=txt||'';}
  function mostrarCapa(vid,url){
    var img=document.getElementById('capa-'+vid);
    if(img){img.src=url;img.style.display='block';}
    var sc=document.getElementById('semcapa-'+vid);
    if(sc)sc.style.display='none';
  }
  function atualizarGoogle(vid){
    var t=campo('titulo',vid),a=campo('artista',vid),g=document.getElementById('google-'+vid);
    if(!g)return;
    var q=((t?t.value:'')+' '+(a?a.value:'')+' album').trim();
    g.href='https://www.google.com/search?q='+encodeURIComponent(q);
  }
  function cardEl(vid){return document.querySelector('.f[data-vid="'+vid+'"]');}
  function ehCapaManual(vid){var c=cardEl(vid);return c&&c.getAttribute('data-capa-manual')==='1';}
  function setCapaManual(vid,v){var c=cardEl(vid);if(c)c.setAttribute('data-capa-manual',v?'1':'0');}
  function aplicarCapaRemota(vid,item,btn,forcar,onOk){
    msgCapa(vid,'Aplicando capa...');
    if(btn)btn.disabled=true;
    var corpo=item.local?{local:item.local}:{url:item.url};
    if(forcar)corpo.forcar=true;
    fetch('/capa/'+encodeURIComponent(vid),{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify(corpo)
    }).then(function(r){return r.json().then(function(d){return {ok:r.ok,status:r.status,d:d};});})
    .then(function(res){
      if(res.status===409&&res.d&&res.d.conflito){
        if(confirm(res.d.erro||'Esta música tem capa manual. Deseja substituir?')){
          aplicarCapaRemota(vid,item,btn,true,onOk);
        }else{msgCapa(vid,'Capa manual mantida.');}
        return;
      }
      if(!res.ok||!res.d.ok){msgCapa(vid,res.d.erro||'Não foi possível aplicar a capa.');return;}
      mostrarCapa(vid,res.d.capa);
      setCapaManual(vid,!!res.d.capa_manual);
      msgCapa(vid,'Capa atualizada!');
      if(onOk)onOk(res.d);
    }).catch(function(){
      msgCapa(vid,'Falha de conexão ao aplicar a capa.');
    }).finally(function(){if(btn)btn.disabled=false;});
  }
  function buscarCapas(vid,btn){
    var inpAlb=document.getElementById('busca-album-'+vid);
    var inpArt=campo('artista',vid);
    var album=(inpAlb?inpAlb.value:'').trim();
    var artista=(inpArt?inpArt.value:'').trim();
    var grid=document.getElementById('grid-capas-'+vid);
    if(grid)grid.innerHTML='';
    if(!album&&!artista){msgCapa(vid,'Digite o nome do álbum ou artista.');return;}
    msgCapa(vid,'Buscando capas...');
    if(btn){btn.disabled=true;btn.textContent='Buscando...';}
    fetch('/buscar_capas',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({album:album,artista:artista})
    }).then(function(r){return r.json();})
    .then(function(d){
      var opcoes=(d&&d.opcoes)||[];
      if(!opcoes.length){msgCapa(vid,'Nenhuma capa encontrada. Use o envio de foto abaixo.');return;}
      msgCapa(vid,'Toque em uma capa para aplicar:');
      opcoes.forEach(function(item){
        var b=document.createElement('button');
        b.type='button';
        b.className='capa-opt';
        var im=document.createElement('img');
        im.src=item.url;
        im.alt=item.album||'Capa';
        im.loading='lazy';
        im.onerror=function(){
          b.remove();
          if(grid&&!grid.children.length)msgCapa(vid,'As capas retornadas não carregaram. Tente enviar uma foto.');
        };
        var sm=document.createElement('small');
        sm.textContent=item.fonte+(item.album?' · '+item.album:'');
        b.appendChild(im);
        b.appendChild(sm);
        b.addEventListener('click',function(){aplicarCapaRemota(vid,item,b);});
        if(grid)grid.appendChild(b);
      });
    }).catch(function(){
      msgCapa(vid,'Erro ao buscar capas.');
    }).finally(function(){if(btn){btn.disabled=false;btn.textContent='Buscar capas';}});
  }

  document.addEventListener('change',function(ev){
    var chk=ev.target;
    if(chk.classList&&chk.classList.contains('chk-incluir')){
      var card=chk.closest('.f');
      if(card)card.classList.toggle('excluida',!chk.checked);
    }
  });
  document.addEventListener('click',function(ev){
    var b=ev.target.closest('button[data-acao]');
    if(!b)return;
    var vid=b.getAttribute('data-vid'),acao=b.getAttribute('data-acao');
    if(acao==='painel'){
      var p=document.getElementById('painel-capa-'+vid);
      if(p)p.style.display=(p.style.display==='none'?'block':'none');
    }else if(acao==='buscar'){
      buscarCapas(vid,b);
    }
  });
  document.addEventListener('input',function(ev){
    var vid=ev.target.getAttribute&&ev.target.getAttribute('data-google');
    if(vid)atualizarGoogle(vid);
  });
  document.addEventListener('keydown',function(ev){
    if(ev.key==='Enter'&&ev.target.id&&ev.target.id.indexOf('busca-album-')===0){
      ev.preventDefault();
      var vid=ev.target.getAttribute('data-vid');
      var btn=ev.target.parentNode.querySelector('button[data-acao="buscar"]');
      buscarCapas(vid,btn);
    }
  });

  // Modal de recorte 1:1 (HTML5 Canvas puro, touch/mouse + zoom)
  var modal=document.getElementById('crop-modal');
  var canvas=document.getElementById('crop-canvas');
  var ctx=canvas.getContext('2d');
  var zoomInp=document.getElementById('crop-zoom');
  var cropMsg=document.getElementById('crop-msg');
  var btnCancelar=document.getElementById('crop-cancelar');
  var btnAplicar=document.getElementById('crop-aplicar');
  var cropImg=null,cropObjUrl=null,cropVid=null,cropZoom=1,cropX=0,cropY=0;
  var arrastando=false,ultX=0,ultY=0,pointerAtivo=null;

  function desenharRecorte(){
    if(!cropImg)return;
    var w=cropImg.naturalWidth,h=cropImg.naturalHeight;
    if(!w||!h)return;
    var base=Math.max(500/w,500/h);
    var dw=w*base*cropZoom,dh=h*base*cropZoom;
    var maxX=Math.max(0,(dw-500)/2),maxY=Math.max(0,(dh-500)/2);
    cropX=Math.max(-maxX,Math.min(maxX,cropX));
    cropY=Math.max(-maxY,Math.min(maxY,cropY));
    ctx.fillStyle='#000';
    ctx.fillRect(0,0,500,500);
    ctx.drawImage(cropImg,(500-dw)/2+cropX,(500-dh)/2+cropY,dw,dh);
  }
  function fecharModal(){
    modal.style.display='none';
    cropImg=null;cropVid=null;arrastando=false;pointerAtivo=null;
    cropMsg.textContent='';
    btnAplicar.disabled=false;btnCancelar.disabled=false;btnAplicar.textContent='Aplicar recorte';
    if(cropObjUrl){URL.revokeObjectURL(cropObjUrl);cropObjUrl=null;}
  }
  document.addEventListener('change',function(ev){
    var inp=ev.target;
    if(inp.type!=='file'||!inp.getAttribute('data-vid'))return;
    var vid=inp.getAttribute('data-vid');
    var file=inp.files&&inp.files[0];
    inp.value='';
    if(!file)return;
    if(cropObjUrl){URL.revokeObjectURL(cropObjUrl);cropObjUrl=null;}
    var url=URL.createObjectURL(file);
    var im=new Image();
    im.onload=function(){
      cropObjUrl=url;cropImg=im;cropVid=vid;
      cropZoom=1;cropX=0;cropY=0;zoomInp.value='1';
      cropMsg.textContent='';
      modal.style.display='flex';
      desenharRecorte();
    };
    im.onerror=function(){
      URL.revokeObjectURL(url);
      msgCapa(vid,'Não foi possível abrir essa imagem.');
    };
    im.src=url;
  });
  zoomInp.addEventListener('input',function(){
    if(!cropImg)return;
    var novo=parseFloat(zoomInp.value)||1;
    var razao=novo/cropZoom;
    cropX*=razao;cropY*=razao;cropZoom=novo;
    desenharRecorte();
  });
  canvas.addEventListener('pointerdown',function(ev){
    if(!cropImg||pointerAtivo!==null)return;
    arrastando=true;pointerAtivo=ev.pointerId;ultX=ev.clientX;ultY=ev.clientY;
    if(canvas.setPointerCapture)canvas.setPointerCapture(ev.pointerId);
    ev.preventDefault();
  });
  canvas.addEventListener('pointermove',function(ev){
    if(!arrastando||ev.pointerId!==pointerAtivo)return;
    var rect=canvas.getBoundingClientRect();
    var esc=rect.width?(500/rect.width):1;
    cropX+=(ev.clientX-ultX)*esc;
    cropY+=(ev.clientY-ultY)*esc;
    ultX=ev.clientX;ultY=ev.clientY;
    desenharRecorte();
    ev.preventDefault();
  });
  function soltar(ev){
    if(ev.pointerId!==pointerAtivo)return;
    arrastando=false;pointerAtivo=null;
  }
  canvas.addEventListener('pointerup',soltar);
  canvas.addEventListener('pointercancel',soltar);
  btnCancelar.addEventListener('click',fecharModal);
  btnAplicar.addEventListener('click',function(){
    if(!cropImg||!cropVid)return;
    var vid=cropVid;
    btnAplicar.disabled=true;btnCancelar.disabled=true;btnAplicar.textContent='Salvando...';
    cropMsg.textContent='';
    canvas.toBlob(function(blob){
      if(!blob){
        cropMsg.textContent='Falha ao gerar JPEG recortado.';
        btnAplicar.disabled=false;btnCancelar.disabled=false;btnAplicar.textContent='Aplicar recorte';
        return;
      }
      var fd=new FormData();
      fd.append('imagem',blob,'capa.jpg');
      var a=campo('artista',vid),alb=campo('album',vid);
      fd.append('artista',a?a.value.trim():'');
      fd.append('album',alb?alb.value.trim():'');
      fetch('/capa/'+encodeURIComponent(vid),{method:'POST',body:fd})
      .then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})
      .then(function(res){
        if(!res.ok||!res.d.ok){
          cropMsg.textContent=res.d.erro||'Não foi possível salvar a capa.';
          btnAplicar.disabled=false;btnCancelar.disabled=false;btnAplicar.textContent='Aplicar recorte';
          return;
        }
        mostrarCapa(vid,res.d.capa);
        setCapaManual(vid,true);
        msgCapa(vid,res.d.salva_cache?'Capa atualizada e salva para este álbum!':'Capa atualizada!');
        fecharModal();
      }).catch(function(){
        cropMsg.textContent='Falha de conexão ao enviar a capa.';
        btnAplicar.disabled=false;btnCancelar.disabled=false;btnAplicar.textContent='Aplicar recorte';
      });
    },'image/jpeg',0.90);
  });

  // --- v8.5: Autocomplete unificado, Outras versoes, Desfazer e Lote ---
  var LOC={{ sugestoes_locais | tojson }};
  var CAMPOS=['titulo','artista','album','genero'];
  var TODOS_CAMPOS=['titulo','artista','album','genero','faixa','disco','ano'];
  var undoMap={},loteMap={},acTimer=null,acCtrl=null,acAbortTimer=null,acReqId=0,acBox=null,acInput=null,acOpts={preencher:true,capa:true};
  var ultimoValor={};

  function normJs(s){return String(s||'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().replace(/[^a-z0-9]+/g,'');}
  function snapCampos(vid){var o={};TODOS_CAMPOS.forEach(function(k){var el=campo(k,vid);o[k]=el?el.value:'';});return o;}
  function gravarUndo(vid,msg,capaTrocada){
    undoMap[vid]={campos:snapCampos(vid),capa:!!capaTrocada};
    var bar=document.getElementById('undo-'+vid);
    if(bar){var s=bar.querySelector('.undo-msg');if(s)s.textContent=msg||'Alteração aplicada.';bar.style.display='flex';}
  }
  function restaurarUndo(vid){
    var u=undoMap[vid];if(!u)return;
    TODOS_CAMPOS.forEach(function(k){var el=campo(k,vid);if(el&&k in u.campos)el.value=u.campos[k];});
    atualizarGoogle(vid);
    var bar=document.getElementById('undo-'+vid);
    if(u.capa){
      fetch('/capa/'+encodeURIComponent(vid),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({acao:'restaurar'})})
      .then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})
      .then(function(res){
        if(res.ok&&res.d.ok){mostrarCapa(vid,res.d.capa);setCapaManual(vid,!!res.d.capa_manual);}
      }).catch(function(){});
    }
    delete undoMap[vid];
    if(bar)bar.style.display='none';
  }
  function checarLote(vid,k,antigo,novo){
    if(k!=='album'&&k!=='artista')return;
    var na=normJs(antigo),nn=normJs(novo);
    if(!na||!nn||na===nn||na==='desconhecido')return;
    var alvos=[];
    document.querySelectorAll('.f[data-vid]').forEach(function(c){
      var ov=c.getAttribute('data-vid');
      if(ov===vid)return;
      var el=campo(k,ov);
      if(el&&normJs(el.value)===na)alvos.push(ov);
    });
    var bar=document.getElementById('lote-'+vid);
    if(!alvos.length||!bar){if(bar)bar.style.display='none';return;}
    loteMap[vid]={campo:k,valor:novo,alvos:alvos};
    var s=bar.querySelector('.lote-msg');
    if(s)s.textContent='Aplicar '+(k==='album'?'álbum':'artista')+' "'+novo+'" em mais '+alvos.length+(alvos.length===1?' faixa?':' faixas?');
    bar.style.display='flex';
  }
  function fecharAc(){if(acBox&&acBox.parentNode)acBox.parentNode.removeChild(acBox);acBox=null;acInput=null;}
  function aplicarItem(vid,kCampo,item,preencherTodos,trocarCapa){
    var antArt=campo('artista',vid)?campo('artista',vid).value:'';
    var antAlb=campo('album',vid)?campo('album',vid).value:'';
    gravarUndo(vid,'Alteração aplicada — você pode desfazer.',false);
    if(preencherTodos){
      TODOS_CAMPOS.forEach(function(k){
        if(item[k]!==undefined&&item[k]!==null&&String(item[k])!==''){
          var el=campo(k,vid);if(el)el.value=String(item[k]);
        }
      });
    }else if(item[kCampo]!==undefined){
      var el=campo(kCampo,vid);if(el)el.value=String(item[kCampo]);
    }
    atualizarGoogle(vid);
    if(trocarCapa&&item.capa){
      aplicarCapaRemota(vid,{url:item.capa},null,false,function(){
        if(undoMap[vid])undoMap[vid].capa=true;
      });
    }
    var nArt=campo('artista',vid)?campo('artista',vid).value:'';
    var nAlb=campo('album',vid)?campo('album',vid).value:'';
    if(normJs(antAlb)!==normJs(nAlb))checarLote(vid,'album',antAlb,nAlb);
    else if(normJs(antArt)!==normJs(nArt))checarLote(vid,'artista',antArt,nArt);
  }
  function sugestoesLocaisCampo(k,q,vid){
    var qn=normJs(q),res=[],seen={};
    function push(o,ch){if(seen[ch]||res.length>=6)return;seen[ch]=1;res.push(o);}
    if(k==='genero'){
      var canon={};
      (LOC.generos||[]).forEach(function(v){canon[normJs(v)]=v;});
      document.querySelectorAll('input[data-ac="genero"]').forEach(function(el){
        var v=el.value.trim();var nv=normJs(v);
        if(v&&(!qn||nv.indexOf(qn)>=0))push({fonte:'Tela',genero:canon[nv]||v},nv);
      });
      (LOC.generos||[]).forEach(function(v){var nv=normJs(v);if(!qn||nv.indexOf(qn)>=0)push({fonte:'Local',genero:v},nv);});
    }else if(k==='artista'){
      document.querySelectorAll('input[data-ac="artista"]').forEach(function(el){
        var v=el.value.trim();if(v&&(!qn||normJs(v).indexOf(qn)>=0))push({fonte:'Tela',artista:v},normJs(v));
      });
      (LOC.artistas||[]).forEach(function(v){if(!qn||normJs(v).indexOf(qn)>=0)push({fonte:'Local',artista:v},normJs(v));});
    }else if(k==='album'){
      document.querySelectorAll('.f[data-vid]').forEach(function(c){
        var ov=c.getAttribute('data-vid'),alb=campo('album',ov),art=campo('artista',ov),ano=campo('ano',ov),gen=campo('genero',ov);
        var av=alb?alb.value.trim():'';
        if(av&&av.toLowerCase()!=='desconhecido'&&(!qn||normJs(av).indexOf(qn)>=0)){
          push({fonte:'Tela',album:av,artista:art?art.value.trim():'',ano:ano?ano.value.trim():'',genero:gen?gen.value.trim():''},normJs((art?art.value:'')+'|'+av));
        }
      });
      (LOC.albuns||[]).forEach(function(it){if(!qn||normJs(it.album).indexOf(qn)>=0)push(Object.assign({fonte:'Local'},it),normJs((it.artista||'')+'|'+it.album));});
    }else if(k==='titulo'){
      (LOC.titulos||[]).forEach(function(it){if(qn&&normJs(it.titulo).indexOf(qn)>=0)push(Object.assign({fonte:'Local'},it),normJs((it.artista||'')+'|'+it.titulo+'|'+(it.album||'')));});
    }
    return res;
  }
  function capaSeguraJs(u){
    var s=String(u||'').trim();
    if(!s)return false;
    if(/^\/(?:capa|capa_local|capa_salva)\/[\w.\/-]+(?:\?\w+=\d+)?$/.test(s)&&s.indexOf('..')<0)return true;
    try{
      var p=new URL(s,window.location.href);
      var h=p.hostname.toLowerCase();
      return (p.protocol==='https:'||p.protocol==='http:')&&
        (h==='coverartarchive.org'||h==='archive.org'||h.slice(-12)==='.archive.org'||
         h.slice(-13)==='.mzstatic.com'||h.slice(-10)==='.ytimg.com');
    }catch(e){return false;}
  }
  function badgesJs(it){
    var out=[],txt=((it.titulo||'')+' '+(it.album||'')).toLowerCase();
    function addB(n){if(out.indexOf(n)<0)out.push(n);}
    if(/\b(?:instrumentals?|karaoke)\b/.test(txt))addB('Instrumental');
    if(/\b(?:live|ao\s+vivo)\b/.test(txt))addB('Ao vivo');
    if(/\b(?:acoustic|ac[uú]stico|unplugged)\b/.test(txt))addB('Acústico');
    if(/\bremix(?:es)?\b/.test(txt))addB('Remix');
    if(/\bremaster(?:ed)?\b/.test(txt))addB('Remaster');
    if(/\s[-–—]\s*(?:single|ep)$/.test((it.album||'').toLowerCase()))addB('Single/EP');
    if(it.coletanea||/\b(?:greatest hits|best of|colet[aâ]nea|compila[cç][aã]o|anthology|antologia|collection)\b/.test(txt))addB('Coletânea');
    return out;
  }
  function renderAc(inp,k,vid,opcoes,msg){
    fecharAc();
    if(!opcoes.length&&!msg)return;
    var box=document.createElement('div');box.className='ac-drop';
    var mostrarHead=(k!=='genero');
    if(k==='artista'){
      mostrarHead=opcoes.some(function(o){return !!(o.titulo||o.album||o.ano||o.faixa||o.capa);});
    }
    if(mostrarHead){
      var hd=document.createElement('div');hd.className='ac-head';
      var l1=document.createElement('label'),c1=document.createElement('input');
      c1.type='checkbox';c1.checked=acOpts.preencher;c1.onchange=function(){acOpts.preencher=c1.checked;};
      l1.appendChild(c1);l1.appendChild(document.createTextNode(' Preencher todos'));hd.appendChild(l1);
      if(k==='titulo'||k==='album'){
        var l2=document.createElement('label'),c2=document.createElement('input');
        var man=ehCapaManual(vid);c2.type='checkbox';c2.checked=man?false:acOpts.capa;
        c2.onchange=function(){acOpts.capa=c2.checked;};
        l2.appendChild(c2);l2.appendChild(document.createTextNode(' Trocar capa'));hd.appendChild(l2);
      }
      box.appendChild(hd);
    }
    opcoes.forEach(function(it){
      var b=document.createElement('button');b.type='button';b.className='ac-opt';
      if((k==='titulo'||k==='album')&&it.capa&&capaSeguraJs(it.capa)){
        var im=document.createElement('img');
        im.className='ac-thumb';im.src=it.capa;im.width=32;im.height=32;im.alt='';im.loading='lazy';
        im.onerror=function(){var ph=document.createElement('span');ph.className='ac-thumb-ph';ph.textContent='♪';im.replaceWith(ph);};
        b.appendChild(im);
      }
      var body=document.createElement('span');body.className='ac-body';
      var main=it[k]||it.titulo||it.album||it.artista||it.genero||'';
      var tit=document.createElement('span');tit.textContent=main;body.appendChild(tit);
      var sub=[];
      if(it.fonte)sub.push(it.fonte);
      if(k!=='artista'&&it.artista)sub.push(it.artista);
      if(k!=='album'&&it.album)sub.push(it.album);
      if(it.ano)sub.push(it.ano);
      if(it.genero&&k!=='genero')sub.push(it.genero);
      if(sub.length){var sm=document.createElement('small');sm.textContent=sub.join(' · ');body.appendChild(sm);}
      if(k==='titulo'||k==='album'){
        var bgs=(it.badges&&it.badges.length)?it.badges:badgesJs(it);
        if(bgs.length){
          var br=document.createElement('div');br.className='ac-badges';
          bgs.forEach(function(bg){
            var sp=document.createElement('span');
            sp.className='badge'+(bg==='Remaster'?'':' warn');
            sp.textContent=bg;br.appendChild(sp);
          });
          body.appendChild(br);
        }
      }
      b.appendChild(body);
      b.addEventListener('mousedown',function(ev){ev.preventDefault();});
      b.addEventListener('click',function(){
        var cks=box.querySelectorAll('.ac-head input[type="checkbox"]');
        var p=cks.length>0?cks[0].checked:false;
        var tc=cks.length>1?cks[1].checked:false;
        aplicarItem(vid,k,it,p,tc);
        fecharAc();
      });
      box.appendChild(b);
    });
    if(msg){var m=document.createElement('div');m.className='ac-msg';m.textContent=msg;box.appendChild(m);}
    inp.parentNode.appendChild(box);
    acBox=box;acInput=inp;
  }
  function dispararAc(inp){
    var k=inp.getAttribute('data-ac'),vid=inp.getAttribute('data-vid'),q=inp.value.trim();
    if(!k||!vid)return;
    var locais=sugestoesLocaisCampo(k,q,vid);
    renderAc(inp,k,vid,locais,k!=='genero'&&q.length>=2?'Buscando online...':'');
    if(k==='genero')return;
    if(acTimer){clearTimeout(acTimer);acTimer=null;}
    if(acAbortTimer){clearTimeout(acAbortTimer);acAbortTimer=null;}
    if(acCtrl){acCtrl.abort();acCtrl=null;}
    if(q.length<2)return;
    acTimer=setTimeout(function(){
      var ctrl=new AbortController();
      acCtrl=ctrl;
      var meuId=++acReqId,estourou=false;
      acAbortTimer=setTimeout(function(){estourou=true;ctrl.abort();},6500);
      var artEl=campo('artista',vid),albEl=campo('album',vid),titEl=campo('titulo',vid);
      fetch('/buscar_metadados',{
        method:'POST',headers:{'Content-Type':'application/json'},signal:ctrl.signal,
        body:JSON.stringify({campo:k,q:q,artista:artEl?artEl.value:'',album:albEl?albEl.value:'',titulo:titEl?titEl.value:''})
      }).then(function(r){if(acAbortTimer){clearTimeout(acAbortTimer);acAbortTimer=null;}return r.json();})
      .then(function(d){
        if(acInput!==inp||meuId!==acReqId)return;
        acCtrl=null;
        var ops=(d&&d.opcoes)||[];
        var aviso=(d&&d.aviso)||(!ops.length?'Sem resultados online':'');
        renderAc(inp,k,vid,ops.length?ops:locais,aviso);
      }).catch(function(err){
        if(acAbortTimer){clearTimeout(acAbortTimer);acAbortTimer=null;}
        if(acInput!==inp||meuId!==acReqId)return;
        acCtrl=null;
        if(estourou)renderAc(inp,k,vid,locais,'API ocupada');
        else if(!err||err.name!=='AbortError')renderAc(inp,k,vid,locais,'Sem resultados online');
      });
    },350);
  }
  document.addEventListener('focusin',function(ev){
    var inp=ev.target;
    if(inp.getAttribute&&inp.getAttribute('data-ac')){
      var k=inp.getAttribute('data-ac'),vid=inp.getAttribute('data-vid');
      ultimoValor[k+'_'+vid]=inp.value;
      dispararAc(inp);
    }
  });
  document.addEventListener('input',function(ev){
    if(ev.target.getAttribute&&ev.target.getAttribute('data-ac'))dispararAc(ev.target);
  });
  document.addEventListener('change',function(ev){
    var inp=ev.target;
    if(inp.getAttribute&&inp.getAttribute('data-ac')){
      var k=inp.getAttribute('data-ac'),vid=inp.getAttribute('data-vid'),ch=k+'_'+vid;
      if(k==='album'||k==='artista')checarLote(vid,k,ultimoValor[ch]||'',inp.value.trim());
      ultimoValor[ch]=inp.value;
    }
  });
  document.addEventListener('click',function(ev){
    if(acBox&&!acBox.contains(ev.target)&&ev.target!==acInput)fecharAc();
    var b=ev.target.closest('button[data-acao]');if(!b)return;
    var ac=b.getAttribute('data-acao'),vid=b.getAttribute('data-vid');
    if(ac==='desfazer'){restaurarUndo(vid);}
    else if(ac==='lote-nao'){var lb=document.getElementById('lote-'+vid);if(lb)lb.style.display='none';delete loteMap[vid];}
    else if(ac==='lote-sim'){
      var l=loteMap[vid];if(!l)return;
      l.alvos.forEach(function(ov){
        gravarUndo(ov,'Alteração em lote aplicada.',false);
        var el=campo(l.campo,ov);if(el)el.value=l.valor;
        atualizarGoogle(ov);
      });
      var lb2=document.getElementById('lote-'+vid);if(lb2)lb2.style.display='none';
      delete loteMap[vid];
    }else if(ac==='usar-alt'){
      var row=b.closest('.alt-item');if(!row)return;
      var item;try{item=JSON.parse(row.getAttribute('data-alt'));}catch(e){return;}
      var box=b.closest('.alt-box');
      var chk=box?box.querySelector('.alt-capa-global'):null;
      aplicarItem(vid,'titulo',item,true,chk?chk.checked:false);
    }
  });
  document.addEventListener('keydown',function(ev){
    if(ev.key==='Escape'){fecharAc();return;}
    if(ev.key==='Enter'&&ev.target.tagName==='INPUT'&&ev.target.type==='text'){
      var fz=ev.target.closest('form[action="/zip"]');
      if(fz){ev.preventDefault();fecharAc();}
    }
  });
})();
</script>{% endif %}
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


PAGINA_ALBUM = """<!doctype html><html lang=pt-BR><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>{{"Álbum não identificado" if sem_album else alb.album}}</title>
<style>body{font-family:sans-serif;margin:16px;max-width:600px}button,a.b{font-size:16px;padding:8px;box-sizing:border-box;width:100%;margin:4px 0}
a.b{display:block;border:1px solid #888;border-radius:6px;text-align:center;color:inherit;text-decoration:none}
a.b.mini{font-size:13px;padding:6px;opacity:.85}
.alb-head{display:flex;gap:12px;align-items:center;margin:12px 0}
.alb-head img{width:90px;height:90px;object-fit:cover;border-radius:8px;flex:0 0 auto}
.alb-head .sem{width:90px;height:90px;border:1px dashed #999;border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:12px;color:#777;flex:0 0 auto;text-align:center;padding:4px;box-sizing:border-box}
.legenda{display:flex;gap:12px;font-size:13px;margin:8px 0}
.legenda span{display:inline-flex;align-items:center;gap:4px}
.dot{width:12px;height:12px;border-radius:3px;display:inline-block}
.dot.v{background:#1b8a3b}.dot.d{background:#d4a017}
.track{display:flex;align-items:center;gap:10px;padding:10px 8px;border-radius:6px;margin:6px 0;border:2px solid #888;box-sizing:border-box}
label.track{cursor:pointer}
.track.verde{border-color:#1b8a3b;background:rgba(27,138,59,.12)}
.track.dourado{border-color:#d4a017;background:rgba(212,160,23,.14)}
.track input[type=checkbox]{width:24px;height:24px;margin:0;flex:0 0 auto;accent-color:#d4a017}
.track .info{flex:1;min-width:0}
.track .info b{display:block;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.track .info small{font-size:12px;opacity:.8}
.acoes-topo{display:flex;gap:6px;margin:8px 0}
.acoes-topo button{flex:1;font-size:14px}
button.btn-ouro{background:#d4a017;border:1px solid #a87e0e;color:#000;font-weight:bold;border-radius:6px;padding:10px;cursor:pointer}
button.btn-ouro:disabled{opacity:.65}
.aviso-alb{border:1px solid #d80;background:rgba(216,136,0,.12);border-radius:6px;padding:8px;font-size:14px;margin:8px 0}</style>
<a class=b href=/>← Voltar para Biblioteca</a>
<div class="alb-head">
{% if capa %}<img src="{{capa}}" alt="{{alb.album}}">{% else %}<div class="sem">Sem capa</div>{% endif %}
<div style="min-width:0"><h2 style="margin:0 0 4px">{{"Álbum não identificado" if sem_album else alb.album}}</h2><div>{{alb.artista}}</div>
<small>{{tem_n}} de {{faixas|length}} no aparelho{% if fonte %} · {{fonte}}{% endif %}</small></div>
</div>
{% if not sem_album %}<a class="b mini" href="/album?artista={{alb.artista|urlencode}}&album={{alb.album|urlencode}}&atualizar=1">↻ Atualizar lista do álbum</a>{% endif %}
<div class="aviso-alb" id="aviso-alb" style="{{'' if aviso else 'display:none'}}">{{aviso}}</div>
{% if sem_album %}<p><small>Essas músicas ainda não têm um álbum identificado. Defina o nome do álbum na tela de revisão para consultar a tracklist completa.</small></p>{% endif %}
<div class="legenda"><span><i class="dot v"></i> Já baixada</span><span><i class="dot d"></i> Faltando</span></div>
{% if faltam_n > 0 %}
<form method=post action=/baixar_faltantes id="form-faltantes">
<input type=hidden name=artista value="{{alb.artista}}">
<input type=hidden name=album value="{{alb.album}}">
<input type=hidden name=ano value="{{ano}}">
<input type=hidden name=genero value="{{genero}}">
<input type=hidden name=capa value="{{capa_remota}}">
<div class="acoes-topo">
<button type="button" onclick="document.querySelectorAll('.chk-falta').forEach(function(c){c.checked=true})">Marcar todas faltantes</button>
<button type="button" onclick="document.querySelectorAll('.chk-falta').forEach(function(c){c.checked=false})">Desmarcar</button>
</div>
{% for t in faixas %}
{% if t.presente %}
<div class="track verde">
<span style="width:24px;text-align:center;font-weight:bold;color:#1b8a3b">✓</span>
<div class="info"><b>{% if multi_disco and t.disco %}D{{t.disco}}-{% endif %}{{t.numero}}. {{t.titulo}}</b>
<small>No aparelho{% if t.duracao %} · {{t.duracao_fmt}}{% endif %}</small></div>
</div>
{% else %}
<label class="track dourado">
<input type="checkbox" class="chk-falta" name="faixa" value="{{t.payload}}" checked>
<div class="info"><b>{% if multi_disco and t.disco %}D{{t.disco}}-{% endif %}{{t.numero}}. {{t.titulo}}</b>
<small>Faltando{% if t.duracao %} · {{t.duracao_fmt}}{% endif %}</small></div>
</label>
{% endif %}
{% endfor %}
<button class="btn-ouro" id="btn-baixar-falt">⬇ Baixar faixas selecionadas</button>
</form>
<script>
(function(){
  var form=document.getElementById('form-faltantes'),btn=document.getElementById('btn-baixar-falt'),av=document.getElementById('aviso-alb');
  if(!form)return;
  form.addEventListener('submit',function(ev){
    var marcadas=form.querySelectorAll('.chk-falta:checked').length;
    if(!marcadas){
      ev.preventDefault();
      if(av){av.textContent='Selecione pelo menos uma faixa faltante para baixar.';av.style.display='block';}
      return;
    }
    if(btn){btn.disabled=true;btn.textContent='Iniciando download...';}
  });
})();
</script>
{% else %}
{% for t in faixas %}
<div class="track verde"><span style="width:24px;text-align:center;font-weight:bold;color:#1b8a3b">✓</span>
<div class="info"><b>{% if multi_disco and t.disco %}D{{t.disco}}-{% endif %}{{t.numero}}. {{t.titulo}}</b><small>No aparelho{% if t.duracao %} · {{t.duracao_fmt}}{% endif %}</small></div></div>
{% endfor %}
{% if not sem_album and not fonte %}<p><small>Não foi possível consultar a lista completa deste álbum agora. Exibindo apenas as faixas locais.</small></p>{% endif %}
{% endif %}
{% if extras_locais %}
<h3 style="margin:14px 0 6px;font-size:15px">Outras faixas no aparelho</h3>
{% for loc in extras_locais %}
<div class="track verde"><span style="width:24px;text-align:center;font-weight:bold;color:#1b8a3b">✓</span>
<div class="info"><b>{% if loc.faixa %}{{loc.faixa}}. {% endif %}{{loc.titulo}}</b><small>No aparelho (fora da lista consultada)</small></div></div>
{% endfor %}
{% endif %}
</html>"""



def coletar_sugestoes_locais(faixas_atuais=None):
    """Monta indice compacto local (cards na tela + biblioteca) para autocomplete instantaneo."""
    generos, artistas, albuns, titulos = {}, {}, {}, {}

    def add_str(mapa, val, normalizar_genero=False):
        v = formatar_genero(val) if normalizar_genero else (val or "").strip()
        if not v or v.lower() == "desconhecido":
            return
        k = norm_busca(v)
        if not k:
            return
        ent = mapa.get(k)
        if ent is None:
            mapa[k] = [v, 1]
        else:
            ent[1] += 1
            if _parece_all_caps(ent[0]) and not _parece_all_caps(v):
                ent[0] = v

    for g in GENEROS_PADRAO:
        gf = formatar_genero(g)
        generos[norm_busca(gf)] = [gf, 1]

    def ingerir(item, capa_url=""):
        if not isinstance(item, dict):
            return
        gen_norm = formatar_genero(item.get("genero"))
        add_str(generos, gen_norm, normalizar_genero=True)
        art = (item.get("artista") or "").strip()
        alb = (item.get("album") or "").strip()
        tit = (item.get("titulo") or "").strip()
        capa_ok = _capa_url_segura(capa_url)
        add_str(artistas, art)
        if alb and alb.lower() != "desconhecido":
            ak = (norm_busca(art), norm_busca(alb))
            if ak not in albuns:
                albuns[ak] = {"album": alb, "artista": art, "ano": str(item.get("ano") or ""),
                              "genero": gen_norm, "capa": capa_ok}
        if tit:
            tk = (norm_busca(art), norm_busca(tit), norm_busca(alb))
            if tk not in titulos:
                titulos[tk] = {"titulo": tit, "artista": art, "album": alb if alb.lower() != "desconhecido" else "",
                               "faixa": str(item.get("faixa") or ""), "disco": str(item.get("disco") or "1"),
                               "ano": str(item.get("ano") or ""), "genero": gen_norm,
                               "capa": capa_ok}

    for f in (faixas_atuais or []):
        cu = ("/capa/%s%s" % (f["id"], "?t=%d" % f["capa_t"] if f.get("capa_t") else "")) if f.get("capa") and f.get("id") else ""
        ingerir(f, cu)
    for art_g in escanear_biblioteca():
        for alb_g in art_g.get("albuns", []):
            for f in alb_g.get("faixas", []):
                ingerir(f, f.get("capa") or alb_g.get("capa") or "")

    return {
        "generos": [v[0] for v in sorted(generos.values(), key=lambda x: (-x[1], sem_acento(x[0]).lower()))[:120]],
        "artistas": [v[0] for v in sorted(artistas.values(), key=lambda x: (-x[1], sem_acento(x[0]).lower()))[:120]],
        "albuns": list(albuns.values())[:120],
        "titulos": list(titulos.values())[:150],
    }


def buscar_metadados_opcoes(campo, q, artista="", album="", titulo="", limite=8):
    """Busca unificada para autocomplete (titulo, artista, album, genero) com filtragem estrita e timeout curto."""
    campo = (campo or "").strip().lower()
    q = (q or "").strip()
    artista, album, titulo = (artista or "").strip(), (album or "").strip(), (titulo or "").strip()
    qn = norm_busca(q)
    candidatos_ac, vistos, log = {}, {}, []
    prazo = time.monotonic() + 5.0

    def tempo_restante():
        return prazo - time.monotonic()

    def registrar(item, chave, ordem):
        atual = candidatos_ac.get(chave)
        if atual is None or ordem < atual[0]:
            candidatos_ac[chave] = (ordem, item)
            return atual is None
        return False

    def art_score(cand_art):
        if not artista:
            return 0
        sc_a = _score_match_ac(artista, cand_art, min_ratio=0.72)
        if sc_a is not None:
            return 0 if sc_a[0] == 0 else (1 if sc_a[0] <= 2 else 2)
        return 2 if parecido(artista, cand_art) >= 0.72 else 3

    def art_compativel(cand_art):
        return art_score(cand_art) < 3

    def quer_variantes(texto_q):
        qv = pedida(texto_q or "")
        if re.search(r"\b(?:instrumentals?|karaoke)\b", texto_q or "", re.I):
            qv.add("instrumental")
        if re.search(r"\bcovers?\b", texto_q or "", re.I):
            qv.add("cover")
        return qv

    with trava:
        faixas_ctx = [dict(x) for x in estado.get("faixas", [])]
    loc = coletar_sugestoes_locais(faixas_ctx)

    if campo == "genero":
        out = []
        for g in loc["generos"]:
            gf = formatar_genero(g)
            gk = norm_busca(gf)
            if not gk or gk in vistos:
                continue
            if not qn or qn in gk:
                vistos[gk] = 1
                out.append({"fonte": "Local", "genero": gf})
                if len(out) >= limite:
                    break
        return out, ""

    if not q and not artista and not album and not titulo:
        return [], ""

    q_limpo = sem_extras(q) or q
    quer_q = quer_variantes(q)

    def ordem_artista(nome, sc, fonte):
        tributo = 1 if re.search(r"\b(?:tribute|cover|karaoke)\b", nome, re.I) else 0
        f_ord = {"Local": 0, "iTunes": 1, "MusicBrainz": 2}.get(fonte, 3)
        return (tributo, sc[0], sc[1], f_ord, len(nome), sem_acento(nome).lower())

    def ordem_album(it, sc, raw_alb=""):
        art_mis = art_score(it.get("artista", ""))
        badges = it.get("badges") or []
        var_pen = 1 if any(b in ("Instrumental", "Ao vivo", "Remix", "Cover") and b.lower() not in ("ao vivo" if "live" in quer_q else "",) for b in badges) else 0
        if "live" in quer_q and "Ao vivo" in badges and not any(b in ("Instrumental", "Remix", "Cover") for b in badges):
            var_pen = 0
        if "instrumental" in quer_q and "Instrumental" in badges:
            var_pen = 0
        if "remix" in quer_q and "Remix" in badges:
            var_pen = 0
        col_pen = 1 if "Coletânea" in badges else 0
        sng_pen = 1 if "Single/EP" in badges else 0
        rem_pen = 1 if "Remaster" in badges else 0
        ano = str(it.get("ano") or "")
        ano_ord = ano if re.fullmatch(r"\d{4}", ano) else "9999"
        sem_capa = 0 if it.get("capa") else 1
        return (art_mis, col_pen, var_pen, sng_pen, sc[0], sc[1], rem_pen, sem_capa, ano_ord, sem_acento(raw_alb or it.get("album", "")).lower())

    def ordem_titulo(it, sc):
        art_mis = art_score(it.get("artista", ""))
        badges = it.get("badges") or []
        nao_pedidas = set()
        if "instrumental" not in quer_q:
            nao_pedidas.add("Instrumental")
        if "live" not in quer_q:
            nao_pedidas.add("Ao vivo")
        if "remix" not in quer_q:
            nao_pedidas.add("Remix")
        if "cover" not in quer_q:
            nao_pedidas.add("Cover")
        if "acustico" not in quer_q:
            nao_pedidas.add("Acústico")
        var_pen = 1 if any(b in nao_pedidas for b in badges) else 0
        col_pen = 1 if "Coletânea" in badges else 0
        sng_pen = 1 if "Single/EP" in badges else 0
        all_c = 1 if (_parece_all_caps(it.get("titulo")) or _parece_all_caps(it.get("album"))) else 0
        sem_capa = 0 if it.get("capa") else 1
        ano = str(it.get("ano") or "")
        ano_ord = ano if re.fullmatch(r"\d{4}", ano) else "9999"
        return (art_mis, var_pen, col_pen, sng_pen, sc[0], sc[1], all_c, sem_capa, ano_ord)

    # Sugestoes locais primeiro (com a mesma filtragem de relevancia)
    if campo == "artista":
        for a in loc["artistas"]:
            sc = _score_match_ac(q, a, min_ratio=0.72) if qn else (0, -1.0)
            if sc is not None:
                registrar({"fonte": "Local", "artista": a}, ("a", norm_busca(a)), ordem_artista(a, sc, "Local"))
    elif campo == "album":
        for alb in loc["albuns"]:
            sc = _score_match_ac(q_limpo, alb["album"], min_ratio=0.65, usar_limpar_album=True) if qn else (0, -1.0)
            if sc is None:
                continue
            if not qn and artista and not art_compativel(alb["artista"]):
                continue
            it = {"fonte": "Local", **alb, "genero": formatar_genero(alb.get("genero")),
                  "capa": _capa_url_segura(alb.get("capa")),
                  "badges": _badges_variante("", alb["album"], raw_album=alb["album"])}
            registrar(it, ("alb", norm_busca(alb["artista"]), chave_album(alb["album"])), ordem_album(it, sc, alb["album"]))
    elif campo == "titulo":
        for t in loc["titulos"]:
            sc = _score_match_ac(base(q_limpo), base(sem_extras(t["titulo"])), min_ratio=0.72) if qn else (0, -1.0)
            if sc is None:
                continue
            if not qn and artista and not art_compativel(t["artista"]):
                continue
            it = {"fonte": "Local", **t, "genero": formatar_genero(t.get("genero")),
                  "capa": _capa_url_segura(t.get("capa")),
                  "badges": _badges_variante(t["titulo"], t.get("album", ""), raw_album=t.get("album", ""))}
            registrar(it, ("t", norm_busca(t["artista"]), norm_busca(t["titulo"]), chave_album(t.get("album", ""))), ordem_titulo(it, sc))

    # Nunca concatena `titulo` na busca de album; sempre usa `sem_extras(q)`
    if campo == "titulo":
        termo = " ".join(x for x in (artista, q_limpo) if x).strip()
    elif campo == "album":
        termo = " ".join(x for x in (artista, q_limpo) if x).strip()
    else:
        termo = q

    def itunes_busca(entity, pais, lim=20):
        tr = tempo_restante()
        if tr < 1.0:
            return {}
        return pedir("https://itunes.apple.com/search",
                     {"term": termo, "entity": entity, "limit": lim, "country": pais},
                     0.8, "iTunes", log, timeout=min(4.0, tr), max_espera=min(2.0, tr), tentativas=1)

    remotos = 0
    online_encontrados = 0
    if campo == "titulo" and termo:
        tem_titulo_limpo = False
        lookup_titulo_feito = False
        cids_titulo_buscados = set()

        def processar_track_itunes_ac(g):
            nonlocal remotos, online_encontrados, tem_titulo_limpo
            tit_raw = (g.get("trackName") or "").strip()
            if not tit_raw:
                return
            tit_limpo = sem_extras(tit_raw)
            if qn:
                sc = _score_match_ac(base(q_limpo), base(tit_limpo), min_ratio=0.72)
                if sc is None:
                    return
            else:
                sc = (0, -1.0)
            raw_alb = (g.get("collectionName") or "").strip()
            alb_limpo = re.sub(r" - (Single|EP)$", "", raw_alb)
            art_nome = (g.get("artistName") or "").strip()
            disc_num = max(1, _numero_int(g.get("discNumber"), 1))
            disc_count = max(disc_num, _numero_int(g.get("discCount"), 1))
            coletanea = bool(COLETANEA.search(raw_alb)) or g.get("collectionArtistName") == "Various Artists" or disc_count >= 3
            badges = _badges_variante(tit_raw, alb_limpo, raw_album=raw_alb, coletanea=coletanea)
            arte = _capa_url_segura((g.get("artworkUrl100") or "").replace("100x100bb", "600x600bb"))
            it = {"fonte": "iTunes", "titulo": tit_limpo, "artista": art_nome,
                  "album": alb_limpo, "ano": (g.get("releaseDate") or "")[:4],
                  "faixa": str(g.get("trackNumber") or ""), "disco": str(disc_num),
                  "genero": formatar_genero(g.get("primaryGenreName")),
                  "duracao": round(g["trackTimeMillis"] / 1000) if g.get("trackTimeMillis") else 0,
                  "capa": arte, "coletanea": coletanea, "badges": badges}
            online_encontrados += 1
            if registrar(it, ("t", norm_busca(art_nome), norm_busca(tit_limpo), chave_album(alb_limpo)), ordem_titulo(it, sc)):
                remotos += 1
            nao_pedidas_t = set()
            if "instrumental" not in quer_q:
                nao_pedidas_t.add("Instrumental")
            if "live" not in quer_q:
                nao_pedidas_t.add("Ao vivo")
            if "remix" not in quer_q:
                nao_pedidas_t.add("Remix")
            if "cover" not in quer_q:
                nao_pedidas_t.add("Cover")
            if "acustico" not in quer_q:
                nao_pedidas_t.add("Acústico")
            if (art_compativel(art_nome) and not coletanea
                    and not re.search(r" - (Single|EP)$", raw_alb)
                    and not homonimo(alb_limpo, art_nome)
                    and not any(b in nao_pedidas_t for b in badges)):
                tem_titulo_limpo = True

        for pais in ("BR", "US"):
            if tempo_restante() < 1.0:
                break
            dados = itunes_busca("song", pais, lim=20)
            resultados = dados.get("results", [])
            for g in resultados:
                processar_track_itunes_ac(g)
            # Resgate de 1 /lookup no collectionId explicito mais promissor quando falta faixa limpa
            if not tem_titulo_limpo and not lookup_titulo_feito and tempo_restante() >= 1.0:
                cids_cand = _coletar_cids_resgate(resultados, artista, cids_titulo_buscados)
                if cids_cand:
                    cid_resgate = cids_cand[0]
                    cids_titulo_buscados.add(cid_resgate)
                    lookup_titulo_feito = True
                    tr = tempo_restante()
                    lk = pedir("https://itunes.apple.com/lookup",
                               {"id": cid_resgate, "entity": "song", "limit": 200, "country": pais},
                               0.8, "iTunes", log, timeout=min(4.0, tr), max_espera=min(2.0, tr), tentativas=1)
                    for g in lk.get("results", []):
                        if g.get("wrapperType") == "track" and g.get("kind") == "song":
                            processar_track_itunes_ac(g)
            if (remotos >= 4 and tem_titulo_limpo) or (lookup_titulo_feito and tem_titulo_limpo):
                break
        if remotos < 3 and q_limpo and tempo_restante() >= 1.2:
            qr = 'recording:"%s"' % q_limpo.replace('"', " ")
            if artista:
                qr += ' AND artist:"%s"' % artista.replace('"', " ")
            mb = pedir("https://musicbrainz.org/ws/2/recording", {"query": qr, "fmt": "json", "limit": 10},
                       1.1, "MusicBrainz", log, timeout=min(4.0, tempo_restante()), max_espera=0.8, tentativas=1)
            for g in mb.get("recordings", []):
                tit_raw = (g.get("title") or "").strip()
                if not tit_raw:
                    continue
                tit_limpo = sem_extras(tit_raw)
                sc = _score_match_ac(base(q_limpo), base(tit_limpo), min_ratio=0.72) if qn else (0, -1.0)
                if sc is None:
                    continue
                na = "".join(c.get("name", "") + c.get("joinphrase", "") for c in g.get("artist-credit", []))
                rels = g.get("releases") or [{}]
                rel = rels[0] if isinstance(rels[0], dict) else {}
                grupo = rel.get("release-group") or {}
                raw_alb = (rel.get("title") or "").strip()
                faixa_mb, disco_mb = _extrair_faixa_disco_mb(rel.get("media"))
                secs = list(grupo.get("secondary-types") or [])
                coletanea = bool(secs) or bool(COLETANEA.search(raw_alb)) or _numero_int(disco_mb, 1) >= 3
                badges = _badges_variante(tit_raw, raw_alb, raw_album=raw_alb,
                                          disambig=g.get("disambiguation") or "", secundarios=secs,
                                          primary_type=grupo.get("primary-type") or "", coletanea=coletanea)
                capa_mb = _capa_url_segura("https://coverartarchive.org/release/%s/front-500" % rel["id"]) if rel.get("id") else ""
                it = {"fonte": "MusicBrainz", "titulo": tit_raw, "artista": na,
                      "album": raw_alb, "ano": (rel.get("date") or "")[:4],
                      "faixa": faixa_mb, "disco": disco_mb,
                      "genero": escolher_genero_mb(g.get("genres"), g.get("tags")),
                      "duracao": round(g["length"] / 1000) if g.get("length") else 0,
                      "capa": capa_mb, "coletanea": coletanea, "badges": badges}
                online_encontrados += 1
                if registrar(it, ("t", norm_busca(na), norm_busca(tit_raw), chave_album(raw_alb)), ordem_titulo(it, sc)):
                    remotos += 1

    elif campo == "artista" and termo:
        dados = itunes_busca("musicArtist", "BR", lim=20)
        for g in dados.get("results", []):
            nome = (g.get("artistName") or "").strip()
            if not nome:
                continue
            sc = _score_match_ac(q, nome, min_ratio=0.72) if qn else (0, -1.0)
            if sc is None:
                continue
            it = {"fonte": "iTunes", "artista": nome, "genero": formatar_genero(g.get("primaryGenreName"))}
            online_encontrados += 1
            if registrar(it, ("a", norm_busca(nome)), ordem_artista(nome, sc, "iTunes")):
                remotos += 1
        if remotos < 3 and tempo_restante() >= 1.2:
            mb = pedir("https://musicbrainz.org/ws/2/artist", {"query": 'artist:"%s"' % termo.replace('"', " "), "fmt": "json", "limit": 10},
                       1.1, "MusicBrainz", log, timeout=min(4.0, tempo_restante()), max_espera=0.8, tentativas=1)
            for g in mb.get("artists", []):
                nome = (g.get("name") or "").strip()
                if not nome:
                    continue
                sc = _score_match_ac(q, nome, min_ratio=0.72) if qn else (0, -1.0)
                if sc is None:
                    continue
                it = {"fonte": "MusicBrainz", "artista": nome, "genero": escolher_genero_mb(g.get("genres"), g.get("tags"))}
                online_encontrados += 1
                if registrar(it, ("a", norm_busca(nome)), ordem_artista(nome, sc, "MusicBrainz")):
                    remotos += 1

    elif campo == "album" and termo:
        achou_alb_forte = False

        def registrar_album_itunes(g):
            nonlocal remotos, online_encontrados, achou_alb_forte
            raw_alb = (g.get("collectionName") or "").strip()
            if not raw_alb:
                return
            alb_limpo = re.sub(r" - (Single|EP)$", "", raw_alb)
            art_nome = (g.get("artistName") or "").strip()
            if qn:
                sc = _score_match_ac(q_limpo, alb_limpo, min_ratio=0.65, usar_limpar_album=True)
                if sc is None:
                    return
            elif artista and not art_compativel(art_nome):
                return
            else:
                sc = (0, -1.0)
            disc_count = max(1, _numero_int(g.get("discCount"), 1))
            disc_num = max(1, _numero_int(g.get("discNumber"), 1))
            coletanea = (bool(COLETANEA.search(raw_alb)) or g.get("collectionArtistName") == "Various Artists"
                         or disc_count >= 3 or disc_num >= 3)
            badges = _badges_variante("", alb_limpo, raw_album=raw_alb, coletanea=coletanea)
            arte = _capa_url_segura((g.get("artworkUrl100") or "").replace("100x100bb", "600x600bb"))
            it = {"fonte": "iTunes", "album": alb_limpo,
                  "artista": art_nome, "ano": (g.get("releaseDate") or "")[:4],
                  "genero": formatar_genero(g.get("primaryGenreName")),
                  "capa": arte, "coletanea": coletanea, "badges": badges}
            online_encontrados += 1
            if registrar(it, ("alb", norm_busca(art_nome), chave_album(alb_limpo)), ordem_album(it, sc, raw_alb)):
                remotos += 1
            if (sc[0] == 0 and art_score(art_nome) <= 1 and not coletanea
                    and not any(b in ("Instrumental", "Ao vivo", "Remix", "Cover", "Single/EP") for b in badges)):
                achou_alb_forte = True

        for pais in ("BR", "US"):
            if tempo_restante() < 1.0:
                break
            dados = itunes_busca("album", pais, lim=20)
            for g in dados.get("results", []):
                registrar_album_itunes(g)
            if remotos >= 4 and achou_alb_forte:
                break
        # Fallback por entity=song (1 chamada) quando entity=album omite o album principal (ex.: album explicito)
        if not achou_alb_forte and tempo_restante() >= 1.0:
            dados_song = itunes_busca("song", "BR", lim=50)
            cids_vistos = set()
            for g in dados_song.get("results", []):
                cid_s = str(g.get("collectionId") or "").strip()
                if cid_s and cid_s in cids_vistos:
                    continue
                if cid_s:
                    cids_vistos.add(cid_s)
                registrar_album_itunes(g)
        if remotos < 3 and q_limpo and tempo_restante() >= 1.2:
            qa = 'releasegroup:"%s"' % q_limpo.replace('"', " ")
            if artista:
                qa += ' AND artist:"%s"' % artista.replace('"', " ")
            mb = pedir("https://musicbrainz.org/ws/2/release-group", {"query": qa, "fmt": "json", "limit": 10},
                       1.1, "MusicBrainz", log, timeout=min(4.0, tempo_restante()), max_espera=0.8, tentativas=1)
            for g in mb.get("release-groups", []):
                raw_alb = (g.get("title") or "").strip()
                if not raw_alb:
                    continue
                sc = _score_match_ac(q_limpo, raw_alb, min_ratio=0.65, usar_limpar_album=True) if qn else (0, -1.0)
                if sc is None:
                    continue
                na = "".join(c.get("name", "") + c.get("joinphrase", "") for c in g.get("artist-credit", []))
                secs = list(g.get("secondary-types") or [])
                coletanea = bool(secs) or bool(COLETANEA.search(raw_alb))
                badges = _badges_variante("", raw_alb, raw_album=raw_alb, secundarios=secs,
                                          primary_type=g.get("primary-type") or "", coletanea=coletanea)
                capa_mb = _capa_url_segura("https://coverartarchive.org/release-group/%s/front-500" % g["id"]) if g.get("id") else ""
                it = {"fonte": "MusicBrainz", "album": raw_alb, "artista": na,
                      "ano": (g.get("first-release-date") or "")[:4],
                      "genero": escolher_genero_mb(g.get("genres"), g.get("tags")),
                      "capa": capa_mb, "coletanea": coletanea, "badges": badges}
                online_encontrados += 1
                if registrar(it, ("alb", norm_busca(na), chave_album(raw_alb)), ordem_album(it, sc, raw_alb)):
                    remotos += 1

    opcoes = [v[1] for v in sorted(candidatos_ac.values(), key=lambda x: x[0])[:limite]]

    def _eh_erro_ocupado(msg):
        ml = msg.lower()
        return any(tok in ml for tok in ("ocupado", "429", "403", "503", "timeout", "timed out"))

    itunes_erro_ocupado = any(x.startswith("iTunes ") and _eh_erro_ocupado(x) for x in log)
    if online_encontrados > 0:
        aviso = ""
    elif itunes_erro_ocupado:
        aviso = "API ocupada"
    elif not opcoes:
        aviso = "Sem resultados online"
    else:
        aviso = ""
    return opcoes, aviso

@app.before_request
def so_local():
    if request.host.split(":")[0] not in ("127.0.0.1", "localhost"):
        abort(403)
    origem = request.headers.get("Origin")
    if request.method == "POST" and origem and urlparse(origem).netloc != request.host:
        abort(403)


@app.get("/")
def inicio():
    fase = estado["fase"]
    bib = escanear_biblioteca() if fase in ("parado", "erro", "pronto") else []
    sug = coletar_sugestoes_locais(estado.get("faixas", [])) if fase == "revisar" else {}
    return render_template_string(PAGINA, e=estado, biblioteca=bib, sugestoes_locais=sug)


@app.post("/baixar")
def baixar():
    url = request.form.get("url", "").strip()
    host = urlparse(url).hostname or ""
    if not (host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")):
        with trava:
            if estado["fase"] != "baixando":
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


def encontrar_faixa(vid):
    for f in estado["faixas"]:
        if f.get("id") == vid:
            return f
    return None


@app.get("/capa/<vid>")
def capa(vid):
    if not re.fullmatch(r"[\w-]+", vid) or not estado["pasta"]:
        abort(404)
    arq = estado["pasta"] / (vid + ".jpg")
    if not arq.exists():
        abort(404)
    return arq.read_bytes(), 200, {"Content-Type": "image/jpeg", "Cache-Control": "no-cache"}


@app.get("/capa_salva/<chave>")
def capa_salva(chave):
    if not re.fullmatch(r"\w+", chave):
        abort(404)
    base = pasta_capas_salvas().resolve()
    arq = (base / (chave + ".jpg")).resolve()
    if arq.parent != base or not arq.exists():
        abort(404)
    return arq.read_bytes(), 200, {"Content-Type": "image/jpeg", "Cache-Control": "no-cache"}


@app.post("/buscar_capas")
def buscar_capas():
    dados = request.get_json(silent=True) or request.form
    album = (dados.get("album") or "").strip()
    artista = (dados.get("artista") or "").strip()
    if not album and not artista:
        return jsonify({"opcoes": []})
    return jsonify({"opcoes": buscar_capas_opcoes(album, artista, limite=6)})


@app.post("/buscar_metadados")
def buscar_metadados():
    dados = request.get_json(silent=True) or request.form
    campo = (dados.get("campo") or dados.get("tipo") or "").strip().lower()
    if campo not in ("titulo", "artista", "album", "genero"):
        return jsonify({"ok": False, "erro": "Campo inválido.", "opcoes": []}), 400
    opcoes, aviso = buscar_metadados_opcoes(
        campo, dados.get("q") or "", artista=dados.get("artista") or "",
        album=dados.get("album") or "", titulo=dados.get("titulo") or "", limite=8,
    )
    return jsonify({"ok": True, "campo": campo, "opcoes": opcoes, "aviso": aviso})


@app.post("/capa/<vid>")
def atualizar_capa(vid):
    if not re.fullmatch(r"[\w-]+", vid):
        abort(404)
    with trava:
        pasta = estado["pasta"]
        f = encontrar_faixa(vid) if pasta else None
    if not pasta or not f:
        abort(404)

    destino = pasta / (vid + ".jpg")
    backup = pasta / (vid + ".jpg.bak")
    salva_cache = False
    origem = "escolha"
    capa_manual = False
    bak_meta = None

    def fazer_backup():
        nonlocal bak_meta
        if destino.exists():
            bak_meta = {"capa": bool(f.get("capa")), "capa_origem": f.get("capa_origem", ""), "capa_manual": _eh_capa_manual(f)}
            copiar_atomico(destino, backup)

    arq = request.files.get("imagem")
    if arq is not None:
        dados_img = arq.read(TAMANHO_MAX_CAPA + 1)
        if not dados_img or len(dados_img) > TAMANHO_MAX_CAPA:
            return jsonify({"ok": False, "erro": "Imagem vazia ou grande demais (máx. 15 MB)."}), 400
        try:
            fazer_backup()
            salvar_jpeg(dados_img, destino)
        except Exception:
            return jsonify({"ok": False, "erro": "Arquivo de imagem inválido."}), 400
        artista = (request.form.get("artista") or f.get("artista") or "").strip()
        album = (request.form.get("album") or f.get("album") or "").strip()
        try:
            salva_cache = salvar_capa_pessoal(destino, artista, album) is not None
        except Exception as e:
            print("Capa personalizada nao salva no cache:", e)
        origem, capa_manual = "manual", True
    else:
        payload = request.get_json(silent=True) or request.form
        acao = (payload.get("acao") or "").strip().lower()
        if acao == "restaurar":
            if not backup.exists():
                return jsonify({"ok": False, "erro": "Não há backup de capa para restaurar."}), 404
            try:
                copiar_atomico(backup, destino)
                try:
                    backup.unlink()
                except OSError:
                    pass
            except Exception:
                return jsonify({"ok": False, "erro": "Não foi possível restaurar o backup."}), 500
            ts = int(time.time() * 1000)
            with trava:
                meta = f.pop("capa_bak_meta", None) or {}
                f["capa"] = True
                f["capa_origem"] = meta.get("capa_origem", "")
                f["capa_manual"] = bool(meta.get("capa_manual"))
                f["capa_t"] = ts
                salvar_json_atomico(pasta / (vid + ".json"), f)
            return jsonify({"ok": True, "capa": "/capa/%s?t=%d" % (vid, ts), "origem": f["capa_origem"],
                            "capa_manual": f["capa_manual"], "tem_backup": False})

        forcar = str(payload.get("forcar") or "").lower() in ("1", "true", "sim", "yes")
        if _eh_capa_manual(f) and not forcar:
            return jsonify({"ok": False, "erro": "Esta música tem capa manual. Confirme para substituir.",
                            "conflito": True, "capa_manual": True}), 409

        chave_local = (payload.get("local") or "").strip()
        url = (payload.get("url") or "").strip()
        if not chave_local and url.startswith("/capa_salva/"):
            m = re.fullmatch(r"/capa_salva/(\w+)(?:\?[^#]*)?", url)
            if m:
                chave_local = m.group(1)
        if not chave_local and url.startswith("/capa_local/"):
            from urllib.parse import unquote
            m = re.fullmatch(r"/capa_local/([^/?#]+)/([^/?#]+)(?:\?[^#]*)?", url)
            if m:
                pl_l, vid_l = unquote(m.group(1)), unquote(m.group(2))
                if not pl_l or pl_l in (".", "..") or "/" in pl_l or "\\" in pl_l or "\x00" in pl_l or not re.fullmatch(r"[\w-]+", vid_l):
                    return jsonify({"ok": False, "erro": "Referência de capa local inválida."}), 400
                base_t = TRABALHO.resolve()
                arq_l = (base_t / pl_l / (vid_l + ".jpg")).resolve()
                if arq_l.parent.parent != base_t or not arq_l.exists():
                    return jsonify({"ok": False, "erro": "Capa local não encontrada."}), 404
                try:
                    fazer_backup()
                    salvar_jpeg(arq_l.read_bytes(), destino)
                except Exception:
                    return jsonify({"ok": False, "erro": "Não foi possível aplicar a capa local."}), 500
                ts = int(time.time() * 1000)
                with trava:
                    f["capa"] = True
                    f["capa_origem"] = "cache"
                    f["capa_manual"] = False
                    f["capa_t"] = ts
                    if bak_meta is not None:
                        f["capa_bak_meta"] = bak_meta
                    salvar_json_atomico(pasta / (vid + ".json"), f)
                return jsonify({"ok": True, "capa": "/capa/%s?t=%d" % (vid, ts), "salva_cache": False,
                                "origem": "cache", "capa_manual": False, "tem_backup": backup.exists()})
        if chave_local:
            if not re.fullmatch(r"\w+", chave_local):
                return jsonify({"ok": False, "erro": "Referência de capa inválida."}), 400
            base = pasta_capas_salvas().resolve()
            arq_local = (base / (chave_local + ".jpg")).resolve()
            if arq_local.parent != base or not arq_local.exists():
                return jsonify({"ok": False, "erro": "Capa salva não encontrada."}), 404
            try:
                fazer_backup()
                salvar_jpeg(arq_local.read_bytes(), destino)
            except Exception:
                return jsonify({"ok": False, "erro": "Não foi possível aplicar a capa salva."}), 500
            origem = "cache"
        elif url:
            if not url_capa_permitida(url):
                return jsonify({"ok": False, "erro": "Origem de imagem não permitida."}), 400
            try:
                fazer_backup()
            except Exception:
                bak_meta = None
            if not baixar_capa([url], destino):
                return jsonify({"ok": False, "erro": "Não foi possível baixar a capa selecionada."}), 502
            origem = "escolha"
        else:
            return jsonify({"ok": False, "erro": "Nenhuma imagem ou URL enviada."}), 400

    ts = int(time.time() * 1000)
    with trava:
        f["capa"] = True
        f["capa_origem"] = origem
        f["capa_manual"] = capa_manual
        f["capa_t"] = ts
        if bak_meta is not None:
            f["capa_bak_meta"] = bak_meta
        salvar_json_atomico(pasta / (vid + ".json"), f)
    return jsonify({"ok": True, "capa": "/capa/%s?t=%d" % (vid, ts), "salva_cache": salva_cache,
                    "origem": origem, "capa_manual": capa_manual, "tem_backup": backup.exists()})


@app.get("/capa_local/<pl>/<vid>")
def capa_local(pl, vid):
    if not pl or pl in (".", "..") or "/" in pl or "\\" in pl or "\x00" in pl:
        abort(404)
    if not re.fullmatch(r"[\w-]+", vid):
        abort(404)
    base_dir = TRABALHO.resolve()
    arq = (base_dir / pl / (vid + ".jpg")).resolve()
    if arq.parent.parent != base_dir or not arq.exists():
        abort(404)
    return arq.read_bytes(), 200, {"Content-Type": "image/jpeg", "Cache-Control": "no-cache"}


@app.get("/album")
def ver_album():
    artista = (request.args.get("artista") or "").strip()
    album = (request.args.get("album") or "").strip()
    if not artista or not album:
        return redirect("/")
    forcar = request.args.get("atualizar") == "1"
    aviso = "Selecione pelo menos uma faixa faltante para baixar." if request.args.get("aviso") == "1" else ""

    art_k, alb_k = norm_busca(artista), chave_album(album)
    sem_album = alb_k == "desconhecido"
    locais, capa_loc = [], ""
    for a in escanear_biblioteca():
        if a["chave"] == art_k:
            for al in a["albuns"]:
                if al["alb_k"] == alb_k:
                    locais = al["faixas"]
                    capa_loc = al["capa"]
                    artista = al["artista"]
                    album = al["album"]
                    break

    oficial = ({"fonte": "", "ano": "", "genero": "", "capa": "", "faixas": []}
               if sem_album else buscar_tracklist_album(artista, album, locais=locais, forcar=forcar))
    faixas_view = []
    usados_loc = set()
    discos_vistos = set()
    for t in oficial.get("faixas") or []:
        match = faixa_ja_existe(t, locais)
        if match:
            usados_loc.add(match["id"])
        dur = _numero_int(t.get("duracao"), 0)
        disco = _numero_int(t.get("disco"), 1)
        discos_vistos.add(disco)
        dur_fmt = "%d:%02d" % divmod(dur, 60) if dur else ""
        payload = json.dumps({
            "numero": t.get("numero") or "",
            "disco": disco,
            "titulo": t.get("titulo") or "",
            "duracao": dur,
            "genero": t.get("genero") or oficial.get("genero") or "",
        }, ensure_ascii=False)
        faixas_view.append({
            "numero": t.get("numero") or "",
            "disco": disco,
            "titulo": t.get("titulo") or "",
            "duracao": dur,
            "duracao_fmt": dur_fmt,
            "presente": bool(match),
            "payload": payload,
        })

    extras_locais = []
    if not faixas_view:
        for idx, loc in enumerate(locais, 1):
            disco = _numero_int(loc.get("disco"), 1)
            discos_vistos.add(disco)
            faixas_view.append({
                "numero": loc.get("faixa") or idx,
                "disco": disco,
                "titulo": loc.get("titulo") or "",
                "duracao": 0,
                "duracao_fmt": "",
                "presente": True,
                "payload": "",
            })
    else:
        extras_locais = [loc for loc in locais if loc["id"] not in usados_loc]

    tem_n = sum(1 for x in faixas_view if x["presente"])
    faltam_n = sum(1 for x in faixas_view if not x["presente"])
    alb_obj = {"artista": artista, "album": album}
    capa_exibir = capa_loc or oficial.get("capa") or ""
    return render_template_string(
        PAGINA_ALBUM, alb=alb_obj, faixas=faixas_view, extras_locais=extras_locais,
        tem_n=tem_n, faltam_n=faltam_n, multi_disco=len(discos_vistos) > 1,
        sem_album=sem_album, aviso=aviso,
        fonte=oficial.get("fonte") or "", ano=oficial.get("ano") or "",
        genero=oficial.get("genero") or "", capa=capa_exibir,
        capa_remota=oficial.get("capa") or "",
    )


@app.post("/baixar_faltantes")
def baixar_faltantes():
    artista = (request.form.get("artista") or "").strip()
    album = (request.form.get("album") or "").strip()
    ano = (request.form.get("ano") or "").strip()
    genero = (request.form.get("genero") or "").strip()
    capa_url = (request.form.get("capa") or "").strip()
    if capa_url and not url_capa_permitida(capa_url):
        capa_url = ""
    raw_list = request.form.getlist("faixa")
    alvos = []
    for raw in raw_list:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and obj.get("titulo"):
                alvos.append(obj)
        except Exception:
            continue
    if not artista or not album:
        return redirect("/")
    if not alvos:
        return redirect("/album?artista=%s&album=%s&aviso=1" % (quote(artista, safe=""), quote(album, safe="")))
    global cancelamento
    with trava:
        if estado["fase"] != "baixando":
            estado["fase"] = "baixando"
            cancelamento = threading.Event()
            threading.Thread(
                target=processar_faltantes,
                args=(artista, album, ano, genero, capa_url, alvos, cancelamento),
                daemon=True,
            ).start()
    return redirect("/")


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
    with trava:
        if estado["fase"] != "revisar" or not estado["pasta"]:
            return redirect("/")
        pasta = estado["pasta"]
        nome = estado["nome"]
        escolhidas = []
        try:
            for i, f in enumerate(estado["faixas"]):
                mudou = False
                for k in ("titulo", "artista", "album", "genero", "faixa", "disco", "ano"):
                    novo = request.form.get("%s_%s" % (k, f["id"]), f.get(k, "")).strip()
                    if novo != str(f.get(k, "") or "").strip():
                        mudou = True
                    f[k] = novo
                if mudou:
                    f["editado_manual"] = True
                f["incluir"] = ("usar%d" % i) in request.form
                salvar_json_atomico(pasta / (f["id"] + ".json"), f)
                if f["incluir"]:
                    escolhidas.append(dict(f))
        except Exception as e:
            estado.update(fase="erro", msg=str(e)[:400])
            return redirect("/")
        if not escolhidas:
            estado.update(aviso="Marque pelo menos uma música em \"Incluir música\" para gerar o ZIP.")
            return redirect("/")
        estado.update(aviso="")
    try:
        onde, aviso = exportar(pasta, nome, escolhidas)
        with trava:
            if estado["fase"] == "revisar" and estado["pasta"] == pasta:
                estado.update(fase="pronto", zip=onde, aviso=aviso)
    except Exception as e:
        with trava:
            if estado["fase"] == "revisar" and estado["pasta"] == pasta:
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
