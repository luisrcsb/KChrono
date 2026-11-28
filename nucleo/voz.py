"""KChrono — locução (TTS) e reprodução de áudio (Fase 4/6).

Backends de fala, em ordem de preferência:

1. **SAPI nativo (comtypes)** — enxerga TANTO as vozes SAPI clássicas
   (``HKLM\\SOFTWARE\\Microsoft\\Speech\\Voices``) QUANTO as vozes *OneCore*
   do Windows 10/11 (``...\\Speech_OneCore\\Voices``), que incluem
   ``Microsoft Daniel`` (pt-BR masculino) e ``Microsoft Maria``. Tudo offline.
2. **pyttsx3** — usado só se o backend nativo não puder ser criado.
3. **modo log** — não quebra o sistema se nada estiver disponível.

Também reproduz arquivos de áudio (WAV via ``winsound``; MP3/outros via
MCI/winmm), usados quando uma frase é substituída por um áudio gravado.

IMPORTANTE: o motor de fala é criado **dentro da thread do locutor**. Criar o
motor na thread principal e falar de outra thread faz o ``runAndWait``/``Speak``
retornar na hora, sem som nenhum.
"""
from __future__ import annotations

import glob
import logging
import os
import shutil
import sys
import tempfile
import threading
from collections import deque
from typing import Dict, List, Optional

log = logging.getLogger("kchrono.voz")

#: Categorias de vozes do Windows (SAPI clássico + OneCore).
CAT_SAPI = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech\Voices"
CAT_ONECORE = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices"
PREFIXO_ONECORE = "onecore:"
PREFIXO_EDGE = "edge:"
#: Vozes neurais offline (Piper/ONNX) — id prefixado aponta para o .onnx em disco.
PREFIXO_PIPER = "piper:"

#: LCIDs conhecidos -> rótulo amigável de idioma.
_IDIOMAS = {
    0x0416: "pt-BR", 0x0816: "pt-PT",
    0x0409: "en-US", 0x0809: "en-GB", 0x0C09: "en-AU",
    0x040A: "es-ES", 0x080A: "es-MX", 0x2C0A: "es-AR",
    0x0411: "ja-JP", 0x040C: "fr-FR", 0x0407: "de-DE",
    0x0410: "it-IT",
}


def _rotulo_idioma(lcid: Optional[int]) -> str:
    if not lcid:
        return ""
    return _IDIOMAS.get(lcid, f"0x{lcid:04x}")


def _codigo_idioma(token) -> Optional[int]:
    try:
        bruto = token.GetAttribute("Language") or ""
        return int(bruto, 16) if bruto else None
    except Exception:
        return None


# ------------------------------------------------------------------ áudio
def _tocar_wav(caminho: str) -> bool:
    try:
        import winsound
        winsound.PlaySound(caminho, winsound.SND_FILENAME)      # bloqueante
        return True
    except Exception as e:
        log.warning("winsound falhou (%s)", e)
        return False


def _tocar_mci(caminho: str) -> bool:
    """Toca MP3/WAV/etc. pelo MCI do Windows (winmm), sem dependências."""
    try:
        import ctypes
        mci = ctypes.windll.winmm.mciSendStringW
        alias = "kchrono_audio"
        mci(f"close {alias}", None, 0, None)
        caminho = os.path.abspath(caminho)
        if mci(f'open "{caminho}" alias {alias}', None, 0, None) != 0:
            if mci(f'open "{caminho}" type mpegvideo alias {alias}',
                   None, 0, None) != 0:
                return False
        mci(f"play {alias} wait", None, 0, None)
        mci(f"close {alias}", None, 0, None)
        return True
    except Exception as e:
        log.warning("MCI falhou (%s)", e)
        return False


def tocar_arquivo(caminho: str) -> bool:
    """Toca um arquivo de áudio (WAV por winsound; demais via MCI)."""
    if not caminho or not os.path.exists(caminho):
        return False
    if caminho.lower().endswith(".wav"):
        return _tocar_wav(caminho)
    return _tocar_mci(caminho) or _tocar_wav(caminho)


def edge_disponivel() -> bool:
    try:
        import edge_tts  # noqa: F401
        return True
    except Exception:
        return False


def espeak_disponivel() -> bool:
    return shutil.which("espeak-ng") is not None or shutil.which("espeak") is not None


def piper_disponivel() -> bool:
    """True quando o pacote ``piper-tts`` está instalado."""
    try:
        import piper  # noqa: F401
        return True
    except Exception:
        return False


def dir_vozes() -> str:
    """Pasta dos modelos neurais (Piper) — gravável, junto do banco.

    Mesmo esquema do banco/log: ``<dados>/vozes`` (no fonte, ``dados/vozes`` do
    projeto; empacotado, ``%APPDATA%\\KChrono\\dados\\vozes``) — fora do
    executável, para não o incharem nem se perderem ao atualizar.
    """
    try:
        from caminhos import dir_dados
        base = str(dir_dados())
    except Exception:
        base = os.path.join(os.path.expanduser("~"), ".kchrono")
    d = os.path.join(base, "dados", "vozes")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as e:
        log.warning("não foi possível criar a pasta de vozes (%s)", e)
    _semear_modelos(d)
    return d


def _semear_modelos(destino: str):
    """Garante que os modelos neurais existam na pasta de runtime.

    No EXE empacotado a pasta é ``%APPDATA%\\KChrono\\dados\\vozes`` e fica
    vazia numa instalação nova — daí a voz neural "nunca aparecer". Copia os
    ``.onnx`` (+ .json) de, nesta ordem: recurso embutido no exe (``_MEIPASS``),
    pasta ao lado do exe (portátil) e a ``dados/vozes`` do projeto-fonte.
    Só copia se a pasta de destino estiver sem nenhum modelo.
    """
    try:
        if os.path.isfile(os.path.join(destino, MARCADOR_SEM_NEURAL)):
            return
        if glob.glob(os.path.join(destino, "*.onnx")):
            return
    except OSError:
        return
    candidatas = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidatas.append(os.path.join(meipass, "dados", "vozes"))
    exe = getattr(sys, "executable", "")
    if exe:
        candidatas.append(os.path.join(os.path.dirname(exe), "dados", "vozes"))
    # fonte do projeto: <raiz>/nucleo/voz.py -> <raiz>/dados/vozes
    candidatas.append(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "dados", "vozes"))
    for origem in candidatas:
        try:
            arquivos = sorted(glob.glob(os.path.join(origem, "*.onnx*")))
        except OSError:
            continue
        if not arquivos:
            continue
        for arq in arquivos:
            alvo = os.path.join(destino, os.path.basename(arq))
            if os.path.isfile(alvo):
                continue
            try:
                shutil.copy2(arq, alvo)
                log.info("voz neural Piper semeada: %s", alvo)
            except OSError as e:
                log.warning("não foi possível copiar a voz %s (%s)", arq, e)
        if glob.glob(os.path.join(destino, "*.onnx")):
            return


def listar_vozes_piper() -> List[Dict]:
    """Modelos Piper instalados (``dados/vozes/*.onnx``)."""
    import glob
    saida: List[Dict] = []
    pasta = dir_vozes()
    if not os.path.isdir(pasta):
        return saida
    for arq in sorted(glob.glob(os.path.join(pasta, "*.onnx"))):
        base = os.path.splitext(os.path.basename(arq))[0]
        qualidade = next((q for q in ("x_low", "low", "medium", "high")
                         if q in base), "")
        # "pt_BR-faber-medium" -> idioma "pt-BR", apelido "Faber"
        idioma, apelido = "", base
        if "_" in base:
            lang, resto = base.split("_", 1)
            pedacos = resto.split("-")
            idioma = f"{lang}-{pedacos[0]}" if pedacos[0] else lang
            apelido = next((p.capitalize() for p in pedacos[1:]
                            if p and p != qualidade), base)
        rotulo = f"Piper · {apelido} (neural)"
        if qualidade:
            rotulo += f" — {qualidade}"
        saida.append({"id": PREFIXO_PIPER + arq, "nome": rotulo, "fonte": "piper",
                      "idiomas": idioma, "lcid": None, "arquivo": arq,
                      "qualidade": qualidade})
    return saida


#: Catálogo curado de modelos Piper pt-BR. Só estes ids são aceitos pelo
#: endpoint de download — nunca aceitamos uma URL do cliente (evita SSRF).
MODELOS_NEURAL = {
    "pt_BR-faber-medium": {
        "rotulo": "Faber · português brasileiro (neural, média)",
        "base": "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
                "pt/pt_BR/faber/medium/",
        "tamanho": 63_221_984,
    },
}

#: Depois de uma remoção explícita, o modelo NÃO pode ser semeado de volta na
#: próxima listagem (senão o botão "remover" não teria efeito).
MARCADOR_SEM_NEURAL = ".nao_semear_piper"


def listar_modelos_neural() -> List[Dict]:
    """Modelos baixáveis e já instalados em ``dados/vozes``."""
    pasta = dir_vozes()
    instalados = {os.path.splitext(os.path.basename(p))[0]
                  for p in glob.glob(os.path.join(pasta, "*.onnx"))}
    return [{"id": nome, "rotulo": info["rotulo"],
             "instalado": nome in instalados,
             "tamanho_mb": round(info["tamanho"] / 1_048_576, 1)}
            for nome, info in MODELOS_NEURAL.items()]


def _nome_modelo_seguro(modelo: str) -> str:
    """Aceita ``id`` ou ``piper:<caminho>`` e devolve só o nome do arquivo."""
    nome = str(modelo or "").strip()
    if nome.startswith(PREFIXO_PIPER):
        nome = nome[len(PREFIXO_PIPER):]
    nome = os.path.basename(nome)
    if nome.lower().endswith(".onnx"):
        nome = nome[:-5]
    if not nome or nome in (".", "..") or any(c in nome for c in "\\/:*?\"<>|"):
        raise ValueError("modelo inválido")
    return nome


def _baixar_arquivo(url: str, destino: str):
    """Download atômico para não deixar `.onnx` truncado em caso de falha."""
    from urllib.request import Request, urlopen

    parte = destino + ".part"
    req = Request(url, headers={"User-Agent": "KChrono/1.2.20"})
    try:
        with urlopen(req, timeout=120) as resposta, open(parte, "wb") as fh:
            while True:
                bloco = resposta.read(1024 * 1024)
                if not bloco:
                    break
                fh.write(bloco)
        if os.path.getsize(parte) < 1024 * 1024:
            raise ValueError("arquivo baixado está vazio ou incompleto")
        os.replace(parte, destino)
    except Exception:
        try:
            if os.path.isfile(parte):
                os.remove(parte)
        except OSError:
            pass
        raise


def instalar_modelo_neural(modelo: str) -> Dict:
    """Baixa um modelo Piper pt-BR (uma vez) e o deixa pronto para uso offline."""
    nome = _nome_modelo_seguro(modelo)
    info = MODELOS_NEURAL.get(nome)
    if not info:
        raise ValueError(f"modelo não disponível: {nome}")
    if not piper_disponivel():
        raise ValueError("pacote piper-tts não está instalado")
    pasta = dir_vozes()
    destino = os.path.join(pasta, nome + ".onnx")
    config = destino + ".json"
    if (os.path.isfile(destino) and os.path.getsize(destino) > 1024 * 1024
            and os.path.isfile(config)):
        return {"ok": True, "modelo": nome, "caminho": destino,
                "ja_instalado": True}
    try:
        _baixar_arquivo(info["base"] + nome + ".onnx", destino)
        _baixar_arquivo(info["base"] + nome + ".onnx.json", config)
    except ValueError:
        raise
    except Exception as e:
        log.warning("falha ao baixar voz neural %s: %s", nome, e)
        raise ValueError(f"falha no download: {e}")
    try:
        marcador = os.path.join(pasta, MARCADOR_SEM_NEURAL)
        if os.path.isfile(marcador):
            os.remove(marcador)
    except OSError:
        pass
    log.info("voz neural instalada: %s", destino)
    return {"ok": True, "modelo": nome, "caminho": destino,
            "ja_instalado": False}


def remover_modelo_neural(modelo: str) -> Dict:
    """Remove apenas um arquivo dentro da pasta de vozes do KChrono."""
    nome = _nome_modelo_seguro(modelo)
    pasta = os.path.realpath(dir_vozes())
    destino = os.path.realpath(os.path.join(pasta, nome + ".onnx"))
    if os.path.dirname(destino) != pasta:
        raise ValueError("modelo fora da pasta de vozes")
    removido = False
    for arquivo in (destino, destino + ".json", destino + ".part"):
        if os.path.isfile(arquivo):
            try:
                os.remove(arquivo)
                removido = True
            except OSError as e:
                raise ValueError(f"não foi possível remover {arquivo}: {e}")
    if removido:
        try:
            with open(os.path.join(pasta, MARCADOR_SEM_NEURAL), "w") as fh:
                fh.write("removida pelo operador\n")
        except OSError as e:
            log.warning("não foi possível marcar a remoção da voz %s: %s", nome, e)
    log.info("voz neural removida: %s", nome)
    return {"ok": True, "modelo": nome, "removido": removido}


def _tocar_pcm(pcm: bytes, sample_rate: int) -> bool:
    """Toca PCM 16-bit mono direto da memória (sem escrever em disco)."""
    if not pcm:
        return False
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    try:
        import winsound
        winsound.PlaySound(buf.getvalue(), winsound.SND_MEMORY)   # bloqueante
        return True
    except Exception as e:
        log.warning("winsound (memória) falhou (%s)", e)
        return False


# ------------------------------------------------------- enumeração de vozes
def _info_token(token, prefixo: str, fonte: str) -> Dict:
    try:
        nome = token.GetDescription()
    except Exception:
        nome = token.Id.rsplit("\\", 1)[-1]
    lcid = _codigo_idioma(token)
    return {"id": prefixo + token.Id, "nome": nome, "fonte": fonte,
            "idiomas": _rotulo_idioma(lcid), "lcid": lcid}


def listar_vozes(tokens: Optional[List[Dict]] = None) -> List[Dict]:
    """Vozes disponíveis: neurais offline (Piper) + SAPI clássico/OneCore."""
    if tokens is None:
        tokens = _listar_vozes_comtypes()
    vistos = set()
    saida: List[Dict] = []
    # Piper primeiro: é neural, offline e a preferência padrão quando existir.
    for v in listar_vozes_piper() + tokens:
        chave = (v["nome"].lower(), v.get("idiomas", ""))
        if chave in vistos:
            continue
        vistos.add(chave)
        saida.append(v)
    return saida


def _listar_vozes_comtypes() -> List[Dict]:
    try:
        import comtypes.client as cc
    except Exception as e:
        log.debug("comtypes indisponível (%s)", e)
        return []
    vozes: List[Dict] = []
    for prefixo, categoria, fonte in (("", CAT_SAPI, "sapi"),
                                      (PREFIXO_ONECORE, CAT_ONECORE, "onecore")):
        try:
            cat = cc.CreateObject("SAPI.SpObjectTokenCategory")
            cat.SetId(categoria, False)
            for token in cat.EnumerateTokens():
                vozes.append(_info_token(token, prefixo, fonte))
        except Exception as e:
            log.debug("categoria de vozes %s falhou: %s", categoria, e)
    return vozes


def _escolher_voz_padrao(vozes: List[Dict]) -> Optional[str]:
    """Prefere voz neural offline (Piper) em pt-BR; depois SAPI/OneCore pt-BR."""
    for v in vozes:
        if v.get("fonte") == "piper" and (v.get("idiomas") or "").startswith("pt-BR"):
            return v["id"]
    for fonte in ("sapi", "onecore"):
        for v in vozes:
            if v["fonte"] == fonte and (v.get("lcid") or 0) & 0x3FF == 0x16:
                return v["id"]
    return vozes[0]["id"] if vozes else None


# --------------------------------------------------------------- backends
class _BackendPiper:
    """Backend neural **offline** (Piper/ONNX) — voz natural em pt-BR.

    Rodo local (onnxruntime), sem internet: ideal para pista. A entonação vem
    do ``noise_scale``/``noise_w_scale`` do modelo; a velocidade é o
    ``length_scale`` (1.0 = normal, >1 = mais lento).
    """

    def __init__(self, caminho_onnx: str, volume: float = 0.9,
                 velocidade: int = 180, ruido: float = 0.667,
                 ruido_w: float = 0.8):
        from piper import PiperVoice
        self._caminho = caminho_onnx
        self._voz = PiperVoice.load(caminho_onnx)
        self._sr = int(self._voz.config.sample_rate)
        self.volume = max(0.0, min(1.0, float(volume)))
        self.velocidade = int(velocidade)
        self.ruido = ruido
        self.ruido_w = ruido_w

    # ----- ajustes -----
    def definir_voz(self, voz_id: str) -> bool:
        """Troca o modelo (recebe o id COM prefixo ``piper:``).

        A interface reenvia a voz em cada auto-save de Voz & Som; recarregar o
        `.onnx` toda vez travava a thread do locutor por segundos e aumentava
        memória. Se já é o modelo atual, não faz nada.
        """
        if not voz_id.startswith(PREFIXO_PIPER):
            return False
        caminho = voz_id[len(PREFIXO_PIPER):]
        if not os.path.isfile(caminho):
            return False
        atual = getattr(self, "_caminho", "")
        if (self._voz is not None and atual
                and os.path.normcase(os.path.abspath(atual))
                == os.path.normcase(os.path.abspath(caminho))):
            return True
        from piper import PiperVoice
        try:
            self._voz = PiperVoice.load(caminho)
            self._sr = int(self._voz.config.sample_rate)
            self._caminho = caminho
            return True
        except Exception as e:
            log.warning("não foi possível carregar a voz Piper %s (%s)", caminho, e)
            return False

    def set_volume(self, valor: float):
        self.volume = max(0.0, min(1.0, float(valor)))

    def set_rate(self, wpm: int):
        self.velocidade = int(wpm)

    # ----- fala -----
    def _config(self):
        from piper import SynthesisConfig
        # 180 wpm <-> length_scale 1.0 (mais rápido => escala menor)
        escala = 180.0 / max(1, self.velocidade)
        return SynthesisConfig(length_scale=max(0.1, escala),
                               noise_scale=self.ruido,
                               noise_w_scale=self.ruido_w,
                               volume=self.volume)

    def falar(self, texto: str):
        """Sintetiza e toca direto da memória (bloqueia até terminar)."""
        pedacos = list(self._voz.synthesize(texto, syn_config=self._config()))
        if not pedacos:
            return
        pcm = b"".join(p.audio_int16_bytes for p in pedacos)
        if not _tocar_pcm(pcm, self._sr):
            log.info("[locução piper] %s", texto)


class _BackendSapi:
    """Backend SAPI nativo (comtypes) — fala vozes clássicas e OneCore."""

    def __init__(self, voz_id: Optional[str] = None, volume: float = 0.9,
                 velocidade: int = 180):
        import comtypes.client as cc
        self._cc = cc
        self._sp = cc.CreateObject("SAPI.SpVoice")
        self._tokens: Dict[str, str] = {}
        for categoria in (CAT_SAPI, CAT_ONECORE):
            try:
                cat = cc.CreateObject("SAPI.SpObjectTokenCategory")
                cat.SetId(categoria, False)
                for token in cat.EnumerateTokens():
                    self._tokens[token.Id] = categoria
            except Exception:
                pass
        self.set_volume(volume)
        self.set_rate(velocidade)
        if voz_id:
            self.definir_voz(voz_id)

    def definir_voz(self, voz_id: str) -> bool:
        bruto = voz_id[len(PREFIXO_ONECORE):] if voz_id.startswith(PREFIXO_ONECORE) else voz_id
        categoria = self._tokens.get(bruto)
        if categoria is None:
            return False
        token = self._cc.CreateObject("SAPI.SpObjectToken")
        token.SetId(bruto, categoria)
        self._sp.Voice = token
        return True

    def set_volume(self, valor: float):
        try:
            self._sp.Volume = max(0, min(100, int(round(float(valor) * 100))))
        except Exception:
            pass

    def set_rate(self, wpm: int):
        try:
            self._sp.Rate = max(-10, min(10, int(round((float(wpm) - 180) / 25))))
        except Exception:
            pass

    def falar(self, texto: str):
        self._sp.Speak(texto, 0)      # 0 = síncrono (bloqueia até terminar)


class _BackendPyttsx3:
    """Fallback via pyttsx3 (ex.: espeak-ng no Linux)."""

    def __init__(self, voz_id: Optional[str] = None, volume: float = 0.9,
                 velocidade: int = 180):
        import pyttsx3
        self._engine = pyttsx3.init()
        self.set_volume(volume)
        self.set_rate(velocidade)
        if voz_id:
            self.definir_voz(voz_id)

    def definir_voz(self, voz_id: str) -> bool:
        if voz_id.startswith(PREFIXO_ONECORE) or voz_id.startswith(PREFIXO_EDGE):
            return False
        try:
            self._engine.setProperty("voice", voz_id)
            return True
        except Exception:
            return False

    def set_volume(self, valor: float):
        try:
            self._engine.setProperty("volume", max(0.0, min(1.0, float(valor))))
        except Exception:
            pass

    def set_rate(self, wpm: int):
        try:
            self._engine.setProperty("rate", int(wpm))
        except Exception:
            pass

    def falar(self, texto: str):
        self._engine.say(texto)
        self._engine.runAndWait()


class _FilaLocutor:
    """Fila com prioridades: controle > fala urgente > fala informativa.

    Uma única fila FIFO fazia uma leitura longa de posições ficar na frente da
    leitura de uma volta/recorde. Com prioridades, o feedback importante nunca
    espera atrás de anúncio informativo, e os informativos antigos são
    descartados quando há acúmulo (evita delay e crescimento de memória).
    """

    def __init__(self, max_informativas: int = 4):
        self._controle: deque = deque()
        self._urgente: deque = deque()
        self._normal: deque = deque()
        self._max_normal = max(1, int(max_informativas))
        self._cond = threading.Condition()

    def put(self, item, prioridade: int = 1):
        with self._cond:
            if prioridade < 0:
                self._controle.append(item)
            elif prioridade == 0:
                self._urgente.append(item)
            else:
                if len(self._normal) >= self._max_normal:
                    # descarta a informação mais antiga — ela já está obsoleta
                    self._normal.popleft()
                self._normal.append(item)
            self._cond.notify()

    def get(self):
        with self._cond:
            while not (self._controle or self._urgente or self._normal):
                self._cond.wait()
            if self._controle:
                return self._controle.popleft()
            if self._urgente:
                return self._urgente.popleft()
            return self._normal.popleft()

    def qsize(self) -> int:
        with self._cond:
            return len(self._controle) + len(self._urgente) + len(self._normal)

    def limpar_falas(self) -> int:
        with self._cond:
            n = len(self._urgente) + len(self._normal)
            self._urgente.clear()
            self._normal.clear()
            return n


class Locutor:
    """Fila priorizada de falas/áudios; degrada para log se não houver TTS."""

    def __init__(self, volume: float = 0.9, velocidade: int = 180,
                 preferir_pt: bool = True):
        self.volume = volume
        self.velocidade = velocidade
        self.voz_id: Optional[str] = None
        self.tts_ativo = False
        self._backend = None
        self._vozes: List[Dict] = []
        self._fila = _FilaLocutor()
        self._pronto = threading.Event()
        self._temp = tempfile.mkdtemp(prefix="kchrono_tts_")

        self._vozes = listar_vozes()
        if preferir_pt:
            self.voz_id = _escolher_voz_padrao(self._vozes)
        elif self._vozes:
            self.voz_id = self._vozes[0]["id"]
        if self._vozes:
            self.tts_ativo = True

        threading.Thread(target=self._loop, daemon=True,
                         name="kchrono-locutor").start()

    # ----- API -----
    def falar(self, texto: str, *, urgente: bool = True):
        """Enfileira uma fala. Informativas podem ir com ``urgente=False``."""
        self._fila.put({"acao": "falar", "texto": texto},
                       0 if urgente else 1)

    def ouvir(self, texto: str):
        """Pré-escuta de uma frase exatamente como será falada."""
        self.falar(texto, urgente=True)

    def tocar_audio(self, caminho: str, *, urgente: bool = True):
        """Toca áudio gravado pela mesma fila (respeita a prioridade)."""
        self._fila.put({"acao": "audio", "caminho": caminho},
                       0 if urgente else 1)

    def definir_voz(self, voz_id: Optional[str]):
        # reflete a escolha na hora (status/botoes); a thread aplica no motor
        self.voz_id = voz_id or None
        self._fila.put({"acao": "voz", "valor": self.voz_id}, -1)

    def set_volume(self, valor: float):
        self.volume = max(0.0, min(1.0, float(valor)))
        self._fila.put({"acao": "volume", "valor": self.volume}, -1)

    def set_velocidade(self, valor: int):
        self.velocidade = int(valor)
        self._fila.put({"acao": "rate", "valor": self.velocidade}, -1)

    def bip(self, freq: int = 440, ms: int = 120):
        """Bipe curto (winsound, Windows)."""
        try:
            import winsound
            winsound.Beep(freq, ms)
        except Exception:
            pass

    def limpar_falas(self) -> int:
        """Descarta falas pendentes (controles permanecem)."""
        return self._fila.limpar_falas()

    def parar(self):
        self._fila.put({"acao": "parar"}, -1)

    def aguardar_pronto(self, timeout: float = 4.0) -> bool:
        """Espera o motor da thread ficar pronto (status confiável)."""
        return self._pronto.wait(timeout)

    def sincronizar(self, timeout: float = 30.0) -> bool:
        """Bloqueia até a fila esvaziar (útil p/ testes e desligamento)."""
        evento = threading.Event()
        self._fila.put({"acao": "_sincronizar", "evento": evento}, -1)
        return evento.wait(timeout)

    # ----- introspecção -----
    def listar_vozes(self) -> List[Dict]:
        # cache: enumerar vozes mexe no registro/COM e não deve rodar a cada
        # consulta (a thread do servidor não inicializa COM).
        return list(self._vozes)

    def recarregar_vozes(self) -> List[Dict]:
        """Reenumera as vozes e passa a usar a neural, se ainda não estiver.

        Usado depois de instalar/remover um modelo Piper em disco.
        """
        self._vozes = listar_vozes()
        self._fila.put({"acao": "relistar"}, -1)
        return list(self._vozes)

    def status(self) -> Dict:
        # "piper" quando a voz escolhida e neural (o motor leva um instante
        # para carregar o modelo — a escolha já vale para a interface).
        if (self.voz_id or "").startswith(PREFIXO_PIPER):
            backend = "piper"
        elif self._backend is not None:
            backend = "sapi"
        else:
            backend = "log"
        return {"tts_ativo": bool(self._backend is not None or self.tts_ativo),
                "volume": self.volume,
                "velocidade": self.velocidade,
                "voz_id": self.voz_id,
                "backend": backend,
                "piper_disponivel": piper_disponivel(),
                "vozes_piper": len([v for v in self._vozes
                                    if v.get("fonte") == "piper"]),
                "edge_disponivel": edge_disponivel(),
                "vozes": self.listar_vozes()}

    # ----- thread -----
    def _criar_backend(self, voz_id: Optional[str]) -> bool:
        """(Re)cria o motor conforme o tipo de voz: neural (Piper) ou SAPI."""
        if voz_id and voz_id.startswith(PREFIXO_PIPER):
            try:
                self._backend = _BackendPiper(voz_id[len(PREFIXO_PIPER):],
                                              volume=self.volume,
                                              velocidade=self.velocidade)
                self.tts_ativo = True
                self.voz_id = voz_id
                log.info("TTS neural offline (Piper) ativo — %s",
                         os.path.basename(voz_id[len(PREFIXO_PIPER):]))
                return True
            except Exception as e:
                log.warning("voz neural Piper indisponível (%s) — "
                            "caindo para SAPI", e)
                self._backend = None
        # SAPI nativo (clássico + OneCore), com pyttsx3 como reserva
        try:
            self._backend = _BackendSapi(voz_id=voz_id, volume=self.volume,
                                         velocidade=self.velocidade)
            self.tts_ativo = True
            log.info("TTS SAPI nativo ativo (thread do locutor)")
            return True
        except Exception as e:
            log.warning("SAPI nativo indisponível (%s) — tentando pyttsx3", e)
            try:
                self._backend = _BackendPyttsx3(voz_id=voz_id, volume=self.volume,
                                                velocidade=self.velocidade)
                self.tts_ativo = True
                log.info("TTS pyttsx3 ativo (thread do locutor)")
                return True
            except Exception as e2:
                log.warning("nenhum TTS disponível (%s) — locução em modo log", e2)
                self._backend = None
                self.tts_ativo = False
                return False

    def _loop(self):
        # COM precisa ser inicializado NESTA thread antes de criar o SAPI
        try:
            import ctypes
            ctypes.windll.ole32.CoInitializeEx(None, 0x2)   # STA
        except Exception:
            pass
        # motor criado AQUI dentro (thread do locutor) — neural ou SAPI
        self._criar_backend(self.voz_id)
        self._pronto.set()

        while True:
            item = self._fila.get()
            if isinstance(item, dict):
                acao = item.get("acao")
                if acao == "parar":
                    continue
                if acao == "_sincronizar":
                    evento = item.get("evento")
                    if evento is not None:
                        evento.set()
                    continue
                if acao == "voz":
                    self._aplicar_voz(item.get("valor"))
                    continue
                if acao == "relistar":
                    self._vozes = listar_vozes()
                    alvo = self.voz_id
                    # se não está na neural, passa a preferir a neural (se houver)
                    if not (alvo and alvo.startswith(PREFIXO_PIPER)):
                        alvo = _escolher_voz_padrao(self._vozes)
                    self._aplicar_voz(alvo)
                    continue
                if acao == "volume":
                    if self._backend:
                        self._backend.set_volume(item.get("valor"))
                    self.volume = item.get("valor", self.volume)
                    continue
                if acao == "rate":
                    if self._backend:
                        self._backend.set_rate(item.get("valor"))
                    self.velocidade = item.get("valor", self.velocidade)
                    continue
                if acao == "audio":
                    self._tocar(item.get("caminho", ""))
                    continue
                texto = item.get("texto", "")
            else:                       # compatibilidade: item cru é fala
                texto = item
            if texto:
                self._dizer(texto)

    def _dizer(self, texto: str):
        vid = self.voz_id or ""
        if vid.startswith(PREFIXO_EDGE) and edge_disponivel():
            if self._dizer_edge(texto, vid[len(PREFIXO_EDGE):]):
                return
        if self._backend is not None:
            try:
                self._backend.falar(texto)
                return
            except Exception as e:
                log.warning("falha ao sintetizar (%s) — segue para o log", e)
        log.info("[locução] %s", texto)

    def _aplicar(self, acao: str, valor):
        """Retrocompatível: aplica voz/volume/velocidade na thread."""
        if acao == "voz":
            self._aplicar_voz(valor)
        elif acao == "volume":
            self.volume = max(0.0, min(1.0, float(valor)))
            if self._backend:
                self._backend.set_volume(self.volume)
        elif acao == "rate":
            self.velocidade = int(valor)
            if self._backend:
                self._backend.set_rate(self.velocidade)

    def _aplicar_voz(self, voz_id: Optional[str]):
        anterior = self.voz_id
        self.voz_id = voz_id or None
        quer_piper = bool(self.voz_id and self.voz_id.startswith(PREFIXO_PIPER))
        tem_piper = isinstance(self._backend, _BackendPiper)
        # trocou de família (SAPI <-> neural): recria o motor
        if quer_piper != tem_piper:
            self._criar_backend(self.voz_id)
            return
        if self._backend is not None and self.voz_id:
            try:
                self._backend.definir_voz(self.voz_id)
            except Exception as e:
                log.warning("não foi possível trocar a voz (%s)", e)
        if anterior != self.voz_id:
            log.info("voz alterada para %s", self.voz_id or "(nenhuma)")

    def _dizer_edge(self, texto: str, short: str) -> bool:
        caminho = os.path.join(self._temp, "edge.mp3")
        try:
            import asyncio
            import edge_tts
            pct = max(-50, min(100, int(round((self.velocidade - 180) / 180 * 100))))
            volume = f"{int((self.volume - 1.0) * 100)}%"

            async def gerar():
                await edge_tts.Communicate(
                    texto, short, rate=f"{pct:+d}%", volume=volume).save(caminho)

            asyncio.run(gerar())
        except Exception as e:
            log.warning("edge-tts falhou (%s) — caindo para SAPI", e)
            return False
        return _tocar_mci(caminho) or _tocar_wav(caminho)

    def _tocar(self, caminho: str):
        if not caminho or not os.path.isfile(caminho):
            log.info("[áudio] arquivo não encontrado: %s", caminho)
            return
        if caminho.lower().endswith(".wav"):
            if _tocar_wav(caminho):
                return
        if _tocar_mci(caminho):
            return
        _tocar_wav(caminho)
