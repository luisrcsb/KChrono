"""KChrono — estado global da aplicação (servidor local).

Ponte entre o driver (hardware), o motor de corrida e a interface web:
uma task asyncio lê o decoder, alimenta o motor e publica eventos para
todos os clientes conectados (WebSocket).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from typing import Dict, List, Optional

from drivers.base import Passing, Status
from drivers.mylaps_p3 import MyLapsP3
from nucleo import Banco, MotorCorrida, TipoSessao
from nucleo.campeonatos import (PADRAO_PILOTOS_POR_CHAVE, PilotoCamp, Regulamento,
                                calcular_pontos, gerar_heats, montar_grids_campeonato,
                                ranking_geral, validar_espectro)
from nucleo.relogio import MonitorDrift, agora_epoch_us, agora_monotonic_us
from nucleo.ring_buffer import RingBuffer
from nucleo.voz import (PREFIXO_PIPER, dir_vozes, instalar_modelo_neural,
                        listar_modelos_neural, piper_disponivel,
                        remover_modelo_neural)
from sync import CtadClient, ErroAuth, Sincronizador
from sync.sincronizador import gerar_resumo
from caminhos import dir_dados
from .config import carregar_config, salvar_config
from .som import OPCOES_SOM_PADRAO, ModuloSom

log = logging.getLogger("kchrono.estado")

TRANS_PONDER_DEMO = 7096340   # último transponder validado em pista
PILOTO_DEMO = "Krathus (demo)"

#: transponder -> piloto (Fase 2: cadastro manual; Fase 3: espelho do CTAD)
CADASTRO_TRANSPONDERS = {TRANS_PONDER_DEMO: 1}


class EstadoApp:
    """Singleton do servidor — uma instância por processo."""

    def __init__(self, host_decoder: str = "192.168.0.50", porta_decoder: int = 5403):
        # banco persistente em dados/kchrono.db (histórico de voltas)
        pasta_dados = dir_dados() / "dados"
        pasta_dados.mkdir(exist_ok=True)
        self.banco = Banco(str(pasta_dados / "kchrono.db"))
        self.driver = MyLapsP3(host_decoder, porta_decoder)
        self.motor: Optional[MotorCorrida] = None
        self.sessao_id: Optional[str] = None
        #: True quando a sessão atual veio do simulador (teste — não oficial)
        self.sessao_simulacao = False
        self.conectado = False
        self.pausado = False
        self.drift = MonitorDrift()
        self.ring = RingBuffer(1000)       # picos da largada
        self.eventos: List[Dict] = []      # log Recente p/ interface (máx 200)
        self._filas: List[asyncio.Queue] = []
        self._task_decoder: Optional[asyncio.Task] = None
        self._task_vigia: Optional[asyncio.Task] = None
        #: loop de auto-conexão do boot (conectar em loop até conseguir)
        self._task_auto_conectar: Optional[asyncio.Task] = None
        self._ultimo_status: Optional[Dict] = None
        #: o operador quer conexão (liga no conectar, desliga no desconectar —
        #: base do auto-reconnect e do watchdog de silêncio)
        self._quer_decoder = False
        #: último frame recebido do decoder (qualquer tipo) — watchdog
        self._ultimo_rx_us: Optional[int] = None
        self._aviso_silencio_em: float = 0.0
        #: força reconexão quando o decoder fica mudo demais (watchdog)
        self._reconectou_silencio_em: float = 0.0
        #: alvo da última conexão manual (COM do EASYLAP, endereço do LapWiz,
        #: sessão do simulador) — preservado no auto-reconnect
        self._decoder_alvo: Optional[str] = None
        self.contadores = {"passings_validos": 0, "ghost_laps": 0, "gaps": 0,
                           "sem_piloto": 0}
        self.inicio_sessao_us: Optional[int] = None
        #: cronômetro da sessão: tempo congelado ao finalizar + pausas acumuladas
        self._tempo_final_s: Optional[float] = None
        #: carência "Tempo para terminar": estado da graça pós-expiração da duração
        self._grace_ativo: bool = False
        self._grace_anunciado_esgotado: bool = False
        self._grace_pilotos_pendentes: set = set()
        self._grace_finalizados: set = set()
        self._grace_todos_anunciado: bool = False
        self._pausa_inicio_us: Optional[int] = None
        self._pausado_total_us: int = 0
        #: regressiva de intervalo (campeonato): {"dur_s", "rotulo", "indice"}
        self._regressiva: Optional[Dict] = None
        self._task_regressiva: Optional[asyncio.Task] = None
        #: contagem regressiva da largada (precisão em ms) — None quando parada:
        #: {"dur_ms": int, "inicio_us": int, "restante_ms": int, "ativa": bool}
        self._largada: Optional[Dict] = None
        self._task_largada: Optional[asyncio.Task] = None
        self.parametros: Dict = {"duracao": 10, "criterio": "tempo",
                                 "tempo_minimo_volta_s": 3}
        #: tempo adicional (em segundos) para concluir a última volta após expirar a duração
        self._tempo_terminar_s: int = 30
        self.som = ModuloSom(ativo=True)
        # recordes para locução (carregados a cada sessão) e tarefa de posições
        self._recorde_pista_us: Optional[int] = None
        self._recorde_pessoal: Dict[int, int] = {}
        self._ultima_leitura_voltas = 0
        self._task_posicoes: Optional[asyncio.Task] = None
        #: tick periódico do cronômetro da sessão (mantém operador e telão
        #: sincronizados mesmo quando a janela em segundo plano é freada)
        self._task_tick: Optional[asyncio.Task] = None

        # --- Gerente de pista: estado da pista + check-in dos pilotos ---
        #: bandeira atual: verde | amarela | vermelha | fechada
        self.bandeira = "verde"
        self.bandeira_motivo = ""
        #: pilotos confirmados (check-in) — só eles entram na próxima sessão
        self.presentes: set = set()

        # --- Campeonato (tipo de sessão em etapas, avanço manual) ---
        #: {"plano": {...}, "indice": int} enquanto um campeonato está em andamento
        self.campeonato_ativo: Optional[Dict] = None

        # --- Fase 3: sincronização com o CTAD ---
        self.config = carregar_config()
        # atalhos F1-F12: mapa tecla -> piloto_id persistido em config.json
        self.atalhos_teclas: Dict[str, int] = dict(
            self.config.get("atalhos_teclas") or {})
        # o simulador é escolha de teste — nunca persiste entre aberturas
        if self.config.get("decoder_tipo") == "simulador":
            self.config["decoder_tipo"] = "p3"
        self.sincronizador = Sincronizador(
            banco=self.banco,
            pista_id=self.config.get("pistaId", "krathus"))

        # driver inicial conforme a config (p3 | easylap | lapwiz)
        try:
            self.driver = self._criar_driver(
                self.config.get("decoder_tipo", "p3"),
                self.config.get("decoder_host"))
        except ValueError as e:
            log.warning("config de decoder inválida (%s) — usando MyLaps P3", e)

        # Fase 4: aplica as preferências de voz/som salvas em config.json
        self._aplicar_config_som()

        # Gerente de pista: restaura o check-in salvo em config.json
        self._carregar_checkin()

        # migra o plano do campeonato salvo no formato antigo (classificação por prova)
        self._migrar_plano_campeonato()

        # piloto de demonstração — só semeia em banco vazio, para não duplicar
        # nem "roubar" o transponder quando o usuário renomeia o piloto demo.
        if not self.banco.listar_pilotos():
            self._piloto_demo_id = self.banco.criar_piloto(PILOTO_DEMO, "demo")
            self.banco.vincular_transponder(TRANS_PONDER_DEMO, self._piloto_demo_id)
        else:
            demo = self.banco.piloto_do_transponder(TRANS_PONDER_DEMO)
            self._piloto_demo_id = demo.id if demo else None

    # ---------------------------------------------------------------- websocket
    #: limite de eventos pendentes por cliente. Um telão lento/em 2º plano não
    #: pode fazer a fila crescer sem fim (era a causa do "lag de minutos"): ao
    #: encher, o evento MAIS ANTIGO é descartado e o /ws reenvia um snapshot
    #: periódico para recompor o estado.
    FILA_MAX = 400

    def assinar(self) -> asyncio.Queue:
        fila: asyncio.Queue = asyncio.Queue(maxsize=self.FILA_MAX)
        self._filas.append(fila)
        return fila

    def cancelar(self, fila: asyncio.Queue):
        if fila in self._filas:
            self._filas.remove(fila)

    def publicar(self, tipo: str, dados: Dict, registrar: bool = True):
        # "tipo"/"ts" são o canal e o carimbo do evento — dados nunca os
        # sobrescrevem (ex.: iniciar sessão manda "tipo": "treino" nos dados,
        # que antes apagava o "tipo": "sessao" e o frontend descartava o evento).
        limpos = {k: v for k, v in (dados or {}).items() if k not in ("tipo", "ts")}
        evento = {"tipo": tipo, "ts": time.strftime("%H:%M:%S"), **limpos}
        # eventos efêmeros (ex.: "semaforo", ~10/s na largada) vão só para os
        # clientes ao vivo — não poluem o log "Recente" nem o snapshot.
        if registrar:
            self.eventos.append(evento)
            del self.eventos[:-200]
        for fila in list(self._filas):
            try:
                fila.put_nowait(evento)
            except asyncio.QueueFull:
                # cliente atrasado: joga fora o mais antigo e mantém o atual
                # (ao vivo > histórico). O snapshot periódico do /ws recompõe
                # o que tiver sido descartado.
                try:
                    fila.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    fila.put_nowait(evento)
                except asyncio.QueueFull:
                    pass

    def _publicar_semaforo(self, dados: Dict):
        """Publica o estado do semáforo sem registrar no log Recente."""
        self.publicar("semaforo", dados, registrar=False)

    # ---------------------------------------------------------------- decoder
    def _on_rejeicao(self, transponder: int, tempo_us: int, passing_number):
        """Callback de ghost lap — registra e publica para a interface."""
        self.contadores["ghost_laps"] += 1
        info = self._resolver_transponder(transponder)
        piloto_id = info[0] if info else None
        nome = info[1] if info else None
        self.publicar("ghost_lap", {"transponder": transponder,
                                    "piloto_id": piloto_id, "nome": nome})
        self.som.ghost_lap()
        log.info("ghost lap rejeitado: transponder %s, delta %.3fs < tempo mínimo",
                 transponder, tempo_us / 1e6)

    def _criar_driver(self, tipo: str, alvo: Optional[str] = None):
        """Fábrica de drivers — p3 (MyLaps) | easylap | lapwiz | simulador."""
        if tipo == "p3":
            return MyLapsP3(alvo or self.config.get("decoder_host", "192.168.0.50"),
                            int(self.config.get("decoder_porta", 5403)),
                            redundante=bool(self.config.get("decoder_redundante", True)),
                            timeout_leitura=float(self.config.get("decoder_sem_dados_s") or 45))
        if tipo == "easylap":
            from drivers.easylap import EasyLap
            return EasyLap(porta=alvo)
        if tipo == "lapwiz":
            from drivers.lapwiz import LapWiz
            return LapWiz(endereco=alvo)
        if tipo == "simulador":
            from drivers.simulador import SimuladorCTAD
            return SimuladorCTAD(banco=self.banco, sessao_key=alvo or "",
                                 velocidade=float(self.config.get("sim_velocidade") or 1.0),
                                 sistema=str(self.config.get("sim_sistema") or "p3"),
                                 resolver_cliente=self._cliente_ctad,
                                 ao_terminar=self._simulador_terminou)
        raise ValueError(f"driver desconhecido: {tipo}")

    def _simulador_terminou(self):
        """Replay do simulador completo (volta a esperar a próxima sessão)."""
        self.publicar("sistema", {"msg": "simulador: replay concluído"
                                         " — abra outra sessão para repetir"})

    async def desconectar_decoder(self) -> None:
        """Encerra o driver atual e a tarefa de leitura, se houver."""
        self._quer_decoder = False
        self._decoder_alvo = None
        self.parar_auto_conectar()
        if self._task_decoder and not self._task_decoder.done():
            self._task_decoder.cancel()
            try:
                await self._task_decoder
            except (asyncio.CancelledError, Exception):
                pass
        self._task_decoder = None
        if self._task_vigia and not self._task_vigia.done():
            self._task_vigia.cancel()
            try:
                await self._task_vigia
            except (asyncio.CancelledError, Exception):
                pass
        self._task_vigia = None
        if self.driver is not None:
            try:
                await self.driver.close()
            except Exception as e:
                log.debug("erro fechando driver: %s", e)
        self.conectado = False

    def _garantir_vigia(self):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._task_vigia is None or self._task_vigia.done():
            self._task_vigia = asyncio.create_task(self._vigiar_decoder())

    # ------------------------------------------------- auto-conexão (boot)
    def decoder_auto_ativo(self) -> bool:
        """Checkbox 'Conectar ao abrir' (padrão ligado)."""
        return bool(self.config.get("decoder_auto", True))

    def definir_decoder_auto(self, ativo: bool) -> Dict:
        cfg = carregar_config()
        cfg["decoder_auto"] = bool(ativo)
        salvar_config(cfg)
        self.config = cfg
        if ativo:
            self.iniciar_auto_conectar()
        else:
            self.parar_auto_conectar()
        return {"ok": True, "ativo": bool(ativo)}

    def voz_contagem_ativa(self) -> bool:
        """Checkbox 'voz na contagem' da configuração da sessão (padrão ligada)."""
        return bool(self.config.get("voz_contagem", True))

    def definir_voz_contagem(self, ativa: bool) -> Dict:
        cfg = carregar_config()
        cfg["voz_contagem"] = bool(ativa)
        salvar_config(cfg)
        self.config = cfg
        return {"ok": True, "ativa": bool(ativa)}

    def contador_s(self) -> int:
        """Segundos da contagem regressiva antes da largada (Configurações)."""
        try:
            return max(0, min(120, int(self.config.get("contador_s", 10))))
        except (TypeError, ValueError):
            return 10

    def tempo_terminar_s(self) -> int:
        """Tempo extra (em segundos) para concluir a última volta após o fim da duração."""
        try:
            return max(5, min(600, int(self.config.get("tempo_terminar_s", self._tempo_terminar_s))))
        except (TypeError, ValueError):
            return self._tempo_terminar_s

    def definir_contador_s(self, contador_s: int) -> Dict:
        """Salva o tempo do contador regressivo (0-120 s) em config.json."""
        try:
            valor = max(0, min(120, int(contador_s)))
        except (TypeError, ValueError):
            raise ValueError("contador inválido — informe 0 a 120 segundos")
        cfg = carregar_config()
        cfg["contador_s"] = valor
        salvar_config(cfg)
        self.config = cfg
        return {"ok": True, "contador_s": valor}

    def definir_tempo_terminar_s(self, tempo_terminar_s: int) -> Dict:
        """Salva o tempo extra para terminar última volta (5-600 s) em config.json."""
        try:
            valor = max(5, min(600, int(tempo_terminar_s)))
        except (TypeError, ValueError):
            raise ValueError("tempo terminar inválido — informe 5 a 600 segundos")
        cfg = carregar_config()
        cfg["tempo_terminar_s"] = valor
        salvar_config(cfg)
        self.config = cfg
        self._tempo_terminar_s = valor
        return {"ok": True, "tempo_terminar_s": valor}

    def telao_tela(self) -> Dict:
        """Monitor escolhido para o telão (Configurações → Telão)."""
        try:
            indice = max(0, int(self.config.get("telao_tela", 1)))
        except (TypeError, ValueError):
            indice = 1
        return {"indice": indice}

    def definir_telao_tela(self, indice: int) -> Dict:
        try:
            indice = max(0, int(indice))
        except (TypeError, ValueError):
            raise ValueError("tela inválida")
        cfg = carregar_config()
        cfg["telao_tela"] = indice
        salvar_config(cfg)
        self.config = cfg
        return {"ok": True, "indice": indice}

    def telao_prefs(self) -> Dict:
        """Preferências de abertura do telão (autostart / tela cheia / estava aberto)."""
        return {
            "indice": self.telao_tela()["indice"],
            "aberto": bool(self.config.get("telao_aberto", False)),
            "autostart": bool(self.config.get("telao_autostart", False)),
            "fullscreen": bool(self.config.get("telao_fullscreen", True)),
        }

    def definir_telao_prefs(self, autostart=None, fullscreen=None) -> Dict:
        """Salva as preferências de abertura do telão em config.json."""
        cfg = carregar_config()
        if autostart is not None:
            cfg["telao_autostart"] = bool(autostart)
        if fullscreen is not None:
            cfg["telao_fullscreen"] = bool(fullscreen)
        salvar_config(cfg)
        self.config = cfg
        prefs = self.telao_prefs()
        return {"ok": True, **prefs}

    # --- colunas do feedback do telao (ordem canonica) ---
    COLUNAS_TELAO = ["posicao", "numero", "piloto", "voltas", "total", "intervalo",
                     "gap", "ultima", "melhor", "velocidade", "ritmo", "mediaN", "est"]

    # colunas visiveis escolhidas pelo operador (ordem canonica no estado)
    def telao_colunas(self) -> Dict:
        """Colunas visíveis no feedback do telão (Configurações → Telão)."""
        bruto = self.config.get("telao_colunas")
        if not isinstance(bruto, (list, tuple)):
            bruto = self.COLUNAS_TELAO
        validas = [c for c in bruto if c in self.COLUNAS_TELAO]
        # sem repetição e mantendo a ordem canônica
        escolhidas = [c for c in self.COLUNAS_TELAO if c in set(validas)]
        if not escolhidas:
            escolhidas = list(self.COLUNAS_TELAO)
        return {"colunas": escolhidas, "disponiveis": list(self.COLUNAS_TELAO)}

    def definir_telao_colunas(self, colunas) -> Dict:
        if isinstance(colunas, str):
            colunas = [c.strip() for c in colunas.split(",") if c.strip()]
        if not isinstance(colunas, (list, tuple)):
            raise ValueError("colunas inválidas")
        escolhidas = [c for c in self.COLUNAS_TELAO if c in set(colunas)]
        if not escolhidas:
            raise ValueError("selecione ao menos uma coluna")
        cfg = carregar_config()
        cfg["telao_colunas"] = escolhidas
        salvar_config(cfg)
        self.config = cfg
        self.publicar("telao_colunas", {"colunas": escolhidas}, registrar=False)
        return {"ok": True, "colunas": escolhidas}

    def iniciar_auto_conectar(self):
        """Dispara o loop de conexão do boot (se ligado e ainda desconectado)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if not self.decoder_auto_ativo() or self.conectado:
            return
        if self._task_auto_conectar is None or self._task_auto_conectar.done():
            self._task_auto_conectar = asyncio.create_task(self._loop_auto_conectar())

    def parar_auto_conectar(self):
        if self._task_auto_conectar and not self._task_auto_conectar.done():
            self._task_auto_conectar.cancel()
        self._task_auto_conectar = None

    def _apos_conectar(self, tipo: str, como: str = "conectado"):
        """Estado comum após (re)conexão bem-sucedida."""
        self._quer_decoder = True
        self.conectado = True
        self._ultimo_rx_us = agora_monotonic_us()
        self.config["decoder_tipo"] = tipo
        extra = ""
        if getattr(self.driver, "porta_usada", None):
            extra += f" ({self.driver.porta_usada})"
        canais = getattr(self.driver, "canais_ativos", 0)
        if canais and canais > 1:
            extra += f" · {canais} canais (redundante)"
        if tipo == "simulador":
            extra += (f" — fonte {self.config.get('sim_sistema', 'p3')}"
                      " · teste/desenvolvimento (não oficial)")
        self.publicar("sistema", {"msg": f"decoder {tipo} {como}{extra}"})
        self._task_decoder = asyncio.create_task(self._ler_decoder())
        self._garantir_vigia()

    async def _loop_auto_conectar(self):
        """Tenta conectar em loop até conseguir (ou até desligarem a chave)."""
        try:
            tentativa = 0
            while self.decoder_auto_ativo() and not self.conectado:
                tentativa += 1
                tipo = self.config.get("decoder_tipo", "p3")
                if tentativa == 1:
                    log.info("auto-conexão do decoder (%s) em loop...", tipo)
                try:
                    self.driver = self._criar_driver(tipo, self._decoder_alvo)
                    await self.driver.connect()
                except (OSError, asyncio.TimeoutError, ValueError) as e:
                    if tentativa == 1:
                        self.publicar("erro", {"msg": f"auto-conexão: {e}"
                                                        " — tentando em loop..."})
                    log.debug("auto-conexão tentativa %d falhou: %s", tentativa, e)
                    await asyncio.sleep(5)
                    continue
                self._apos_conectar(tipo, "conectado (auto-conexão)")
                break
        except asyncio.CancelledError:
            pass

    async def _vigiar_decoder(self):
        """Watchdog: conectado mas sem frames há >20 s = algo errado na rede."""
        try:
            while self._quer_decoder:
                await asyncio.sleep(5)
                if not (self._quer_decoder and self.conectado and self._ultimo_rx_us):
                    continue
                gap = (agora_monotonic_us() - self._ultimo_rx_us) / 1e6
                if gap > 20 and time.monotonic() - self._aviso_silencio_em > 60:
                    self._aviso_silencio_em = time.monotonic()
                    log.warning("decoder silencioso há %.0fs", gap)
                    self.publicar("aviso", {"msg":
                        f"decoder conectado mas sem enviar dados há {gap:.0f}s — "
                        "verifique rede/cabo/loop (o P3 aceita no máx 4 conexões)"})
                # escalada: mudo demais = conexão zumbi/serial morta -> fecha o
                # driver e dispara o auto-reconnect (cobre EASYLAP/LapWiz, que
                # não têm timeout de leitura próprio)
                if gap > 90 and time.monotonic() - self._reconectou_silencio_em > 120:
                    self._reconectou_silencio_em = time.monotonic()
                    log.warning("decoder mudo há %.0fs — forçando reconexão", gap)
                    self.publicar("aviso", {"msg":
                        f"decoder sem dados há {gap:.0f}s — reconectando..."})
                    try:
                        await self.driver.close()
                    except Exception:
                        pass
        except asyncio.CancelledError:
            pass

    async def _tentar_reconectar(self):
        """Loop de auto-reconnect após queda (para no desconectar manual)."""
        try:
            while self._quer_decoder and not self.conectado:
                await asyncio.sleep(5)
                if not self._quer_decoder or self.conectado:
                    break
                tipo = self.config.get("decoder_tipo", "p3")
                log.info("tentando reconectar o decoder (%s)...", tipo)
                try:
                    self.driver = self._criar_driver(tipo, self._decoder_alvo)
                    await self.driver.connect()
                except (OSError, asyncio.TimeoutError, ValueError) as e:
                    log.warning("reconexão ao decoder falhou: %s", e)
                    continue
                self._apos_conectar(tipo, "reconectado")
                break
        except asyncio.CancelledError:
            pass

    async def conectar_decoder(self, tipo: Optional[str] = None,
                               alvo: Optional[str] = None) -> bool:
        """Conecta o driver selecionado: p3 (MyLaps) | easylap | lapwiz."""
        tipo = tipo or self.config.get("decoder_tipo", "p3")
        self._decoder_alvo = alvo        # preservado no auto-reconnect
        if self.conectado and self.driver:
            if tipo == self.config.get("decoder_tipo", "p3"):
                return True                      # já conectado no mesmo driver
            await self.desconectar_decoder()      # trocar de driver
        # encerra tarefa anterior (loop de reconexão pendente, se houver)
        if self._task_decoder and not self._task_decoder.done():
            self._task_decoder.cancel()
            try:
                await self._task_decoder
            except (asyncio.CancelledError, Exception):
                pass
            self._task_decoder = None
        try:
            self.driver = self._criar_driver(tipo, alvo)
            await self.driver.connect()
        except (OSError, asyncio.TimeoutError, ValueError) as e:
            self.publicar("erro", {"msg": f"falha ao conectar ({tipo}): {e}"})
            if self.decoder_auto_ativo():
                self.iniciar_auto_conectar()
            return False
        self._apos_conectar(tipo)
        # simulador: se já há sessão em andamento, começa a emitir já
        if tipo == "simulador" and hasattr(self.driver, "armar_replay"):
            estado_motor = getattr(getattr(self.motor, "estado", None), "value", "")
            if estado_motor not in ("", "parado", "finalizado"):
                self.driver.armar_replay()
        return True

    async def _ler_decoder(self):
        try:
            await self.driver.read_loop(
                on_passing=self._on_passing,
                on_status=self._on_status,
                on_desconhecido=self._on_desconhecido)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("leitura do decoder interrompida: %s", e)
            self.conectado = False
            try:
                await self.driver.close()
            except Exception:
                pass
            if self._quer_decoder:
                self.publicar("erro", {"msg": f"conexão com o decoder caiu ({e})"
                                                  " — tentando reconectar..."})
                self._task_decoder = asyncio.create_task(self._tentar_reconectar())
            else:
                self.publicar("erro", {"msg": f"conexão com o decoder caiu ({e})"})
        else:
            # read_loop terminou sem erro = decoder fechou a conexão
            if self._quer_decoder:
                self.conectado = False
                try:
                    await self.driver.close()
                except Exception:
                    pass
                self.publicar("erro", {"msg": "decoder encerrou a conexão"
                                              " — tentando reconectar..."})
                self._task_decoder = asyncio.create_task(self._tentar_reconectar())

    def _on_status(self, status: Status, pacote):
        self._ultimo_rx_us = agora_monotonic_us()
        drift = self.drift.observar(status.rtc_time if hasattr(status, "rtc_time") else None)
        self._ultimo_status = {
            "temperatura": status.temperatura, "tensao": str(status.tensao or "?"),
            "ruido": status.ruido, "gps": status.gps,
            "decoder_id": status.decoder_id, "drift_us": drift}
        if drift:
            self.publicar("aviso", {"msg": f"drift do decoder: {drift/1e6:.1f}s"})
        self.publicar("status", self._ultimo_status)

    def _on_desconhecido(self, pacote):
        self._ultimo_rx_us = agora_monotonic_us()
        # mensagens cruas ainda não catalogadas (tor=0x1C no P3, notify no LapWiz…)
        if isinstance(pacote, dict) and "tor" in pacote:
            msg = f"mensagem tor=0x{pacote['tor']:04X}"
        else:
            msg = f"mensagem crua: {pacote}"
        self.publicar("decoder", {"msg": msg[:300]})

    def _on_passing(self, passing: Passing, pacote):
        self._ultimo_rx_us = agora_monotonic_us()
        if not self.motor or self.pausado:
            return
        # proteção: pico de tráfego na largada (ring buffer + contagem)
        if not self.ring.push(passing):
            log.warning("ring buffer cheio — passing mais antigo descartado")

        # rejeições (ghost lap) são tratadas pelo callback on_rejeicao
        volta = self.motor.processar_passing(passing)
        self._som_passagem(passing)
        if volta:
            self.contadores["passings_validos"] += 1
            self.publicar("volta", {
                "piloto_id": volta.piloto_id, "nome": self._piloto_nome(volta.piloto_id),
                "numero": volta.numero, "tempo": float(volta.tempo_s)})
            self.publicar("classificacao", {"linhas": self._classificacao()})
            self.publicar("voltas", self.dados_voltas())
            self._anunciar_volta(volta)
            self._processar_volta_grace(volta.piloto_id)

    def _som_passagem(self, passing=None, piloto_id=None):
        """Bip a cada passagem; o líder da sessão tem um bip especial.

        Vale tanto para passagens de transponder (``passing``) quanto para
        voltas lançadas por atalho (``piloto_id``) — os sons são os mesmos.
        """
        if not self.motor:
            return
        eh_lider = False
        if self.som.habilitado("lider"):
            try:
                if piloto_id is None and passing is not None:
                    # o motor já resolveu/cacheou transponder -> piloto na passagem
                    piloto_id = self.motor._mapa_transponders.get(passing.transponder)
                linhas = self.motor.classificacao()
                if piloto_id is not None and linhas and piloto_id == linhas[0].piloto_id:
                    eh_lider = True
            except Exception:
                eh_lider = False
        if eh_lider:
            self.som.bip_lider()
        else:
            self.som.bip_passagem()

    def _piloto_nome(self, piloto_id: int) -> str:
        piloto = self.banco.buscar_piloto(piloto_id)
        return piloto.nome if piloto else str(piloto_id)

    def _nome_falado(self, piloto_id: int) -> str:
        """Nome para o TTS: a fonia cadastrada, ou o nome se não houver."""
        piloto = self.banco.buscar_piloto(piloto_id)
        if not piloto:
            return str(piloto_id)
        return (piloto.fonia or "").strip() or piloto.nome

    @staticmethod
    def _tempo_falado(tempo_us: Optional[int]) -> str:
        """Tempo em segundos para o TTS, ex.: '9,12' ou '1 minuto e 3,50'."""
        if not tempo_us:
            return "0"
        s = tempo_us / 1_000_000
        if s < 60:
            return f"{s:.2f}".replace(".", ",")
        minutos = int(s // 60)
        resto = s - minutos * 60
        return f"{minutos} minuto{'s' if minutos > 1 else ''} e {resto:05.2f}".replace(".", ",")

    def _cfg_som(self) -> Dict:
        return {**OPCOES_SOM_PADRAO, **(self.config.get("som") or {})}

    def _anunciar_volta(self, volta):
        """Locução de cada volta: leitura da volta, recordes e posições a cada N voltas."""
        cfg = self._cfg_som()
        nome = self._nome_falado(volta.piloto_id)
        tempo = self._tempo_falado(volta.tempo_us)

        if cfg.get("anunciar_volta"):
            self.som.falar("volta", numero=volta.numero, nome=nome, tempo=tempo)

        # recorde da pista (mais forte) tem prioridade sobre o recorde pessoal
        if self._recorde_pista_us is None or volta.tempo_us < self._recorde_pista_us:
            self._recorde_pista_us = volta.tempo_us
            self._recorde_pessoal[volta.piloto_id] = volta.tempo_us
            # bip da MENOR VOLTA (7 bipes) — toca antes da locução do recorde
            self.som.bip_menor_volta()
            if cfg.get("anunciar_recorde_pista"):
                self.som.falar("recorde_pista", nome=nome, tempo=tempo)
                self.publicar("volta", {"piloto_id": volta.piloto_id,
                                        "recorde": "pista", "tempo": tempo})
        else:
            anterior = self._recorde_pessoal.get(volta.piloto_id)
            if anterior is None or volta.tempo_us < anterior:
                self._recorde_pessoal[volta.piloto_id] = volta.tempo_us
                if cfg.get("anunciar_recorde_pessoal"):
                    self.som.falar("recorde_pessoal", nome=nome, tempo=tempo)
                    self.publicar("volta", {"piloto_id": volta.piloto_id,
                                            "recorde": "pessoal", "tempo": tempo})

        # leitura de posições a cada N voltas do líder (ex.: a cada 10 voltas)
        # — somente quando o anúncio "durante" está liberado p/ este tipo
        # de sessão (NUNCA no treino)
        cada = int(cfg.get("anunciar_a_cada_voltas") or 0)
        if cada > 0 and self.motor and self._posicoes_durante_ok():
            lider = max((l.voltas for l in self.motor.classificacao()), default=0)
            if lider and lider % cada == 0 and lider != self._ultima_leitura_voltas:
                self._ultima_leitura_voltas = lider
                self._anunciar_posicoes()

    def dados_voltas(self) -> Dict:
        """Voltas volta a volta da sessão atual (para gráficos e Volta-a-volta)."""
        por: Dict[int, Dict] = {}

        def _info_piloto(pid):
            # Tenta pegar da classificação atual (mais completo)
            if self.motor:
                for l in self.motor.classificacao():
                    if l.piloto_id == pid:
                        return {"nome": l.nome, "numero": l.numero, "abreviado": l.abreviado}
            # Fallback para o nome simples
            return {"nome": self._piloto_nome(pid), "numero": None, "abreviado": None}

        # 1) base do banco persistido
        if self.sessao_id and self.banco:
            try:
                voltas = self.banco.voltas_da_sessao(self.sessao_id)
                for v in voltas:
                    if v.piloto_id not in por:
                        info = _info_piloto(v.piloto_id)
                        por[v.piloto_id] = {
                            "piloto_id": v.piloto_id,
                            "nome": info["nome"],
                            "numero": info["numero"],
                            "abreviado": info["abreviado"],
                            "voltas": []
                        }

                    por[v.piloto_id]["voltas"].append({
                        "numero": v.numero,
                        "tempo": round(v.tempo_us / 1e6, 3),
                        "melhor": bool(v.melhor),
                        "recorde": self._recorde_pista_us is not None and v.tempo_us <= self._recorde_pista_us
                    })
            except Exception:
                pass

        # 2) acrescenta / atualiza com voltas em memória do motor da sessão ativa
        if self.motor:
            try:
                for pid, estado in getattr(self.motor, "_pilotos", {}).items():
                    pid_int = int(pid)
                    if pid_int not in por:
                        info = _info_piloto(pid_int)
                        por[pid_int] = {
                            "piloto_id": pid_int,
                            "nome": info["nome"],
                            "numero": info["numero"],
                            "abreviado": info["abreviado"],
                            "voltas": []
                        }

                    item = por[pid_int]
                    mem_voltas = getattr(estado, "voltas", [])
                    # melhor volta para marcar 'melhor'
                    melhor_us = min((getattr(v, "tempo_us", float("inf")) for v in mem_voltas), default=None)
                    existentes = {x["numero"] for x in item["voltas"]}
                    for v in sorted(mem_voltas, key=lambda vv: getattr(vv, "numero", 0)):
                        n = getattr(v, "numero", 0)
                        if n in existentes:
                            continue
                        t_us = getattr(v, "tempo_us", 0)
                        item["voltas"].append({
                            "numero": n,
                            "tempo": round(t_us / 1e6, 3),
                            "melhor": melhor_us is not None and t_us == melhor_us,
                            "recorde": self._recorde_pista_us is not None and t_us <= self._recorde_pista_us
                        })
                    item["voltas"].sort(key=lambda x: x["numero"])
            except Exception:
                pass

        # 3) garante que todos os pilotos do motor apareçam, mesmo sem voltas
        if self.motor:
            try:
                for pid in getattr(self.motor, "_pilotos", {}):
                    pid_int = int(pid)
                    if pid_int not in por:
                        info = _info_piloto(pid_int)
                        por[pid_int] = {
                            "piloto_id": pid_int,
                            "nome": info["nome"],
                            "numero": info["numero"],
                            "abreviado": info["abreviado"],
                            "voltas": []
                        }
            except Exception:
                pass

        pilotos = sorted(por.values(), key=lambda p: -len(p.get("voltas", [])))
        return {"pilotos": pilotos, "parametros": self.parametros}

    def _classificacao(self):
        comp_m = self._comprimento_pista_m()
        # janela da média (N voltas consecutivas): parâmetro da sessão ou config
        try:
            media_n = int((self.parametros or {}).get("media_n") or 0)
        except Exception:
            media_n = 0
        if not media_n:
            try:
                media_n = int(self.config.get("classificacao_media_n") or 0)
            except Exception:
                media_n = 0
        return [{"posicao": l.posicao, "nome": l.nome, "voltas": l.voltas,
                 "tempo": formatar(l.tempo_total_us), "melhor": formatar(l.melhor_volta_us),
                 "melhor_us": l.melhor_volta_us, "ultima": formatar(l.ultima_volta_us),
                 "gap": l.gap, "abreviado": l.abreviado, "numero": l.numero,
                 "intervalo": formatar(l.intervalo_us) if l.intervalo_us else "",
                 "media": formatar(int(l.media_us)) if l.media_us else "-",
                 "media_n": (formatar(int(l.media_n_us)) if l.media_n_us else "-"),
                 "media_n_voltas": l.media_n_voltas,
                 "desvio": formatar(int(l.desvio_us)) if l.desvio_us else "-",
                 "consistencia": f"{l.consistencia_pct:.1f}%" if l.consistencia_pct else "-",
                 "transponder": l.transponder, "suspeita": l.suspeita,
                 # km/h da melhor volta (comprimento real da pista)
                 "velocidade": (f"{comp_m / (l.melhor_volta_us / 1e6) * 3.6:.1f}"
                                if comp_m and l.melhor_volta_us else ""),
                 "piloto_id": l.piloto_id}
                for l in self.motor.classificacao(media_n)]

    # ---------------------------------------------------------------- sessão
    def iniciar_sessao(self, tipo: str, tempo_minimo_s: float = 0, duracao: float = 10, criterio: str = "tempo", media_n: int = 0) -> bool:
        if self.motor and self.motor.estado.value not in ("parado", "finalizado"):
            return False
        # simulador ligado = sessão de teste/desenvolvimento (não oficial)
        self.sessao_simulacao = bool(getattr(self.driver, "simulado", False))
        # sessão nasce vinculada à pista ativa (traçado/comprimento)
        pista_ativa = self.banco.pista_ativa()
        self.sessao_id = self.banco.abrir_sessao(
            pista_id=pista_ativa["id"] if pista_ativa else None,
            tipo=TipoSessao(tipo), simulacao=self.sessao_simulacao)
        self.parametros = {"duracao": duracao, "criterio": criterio,
                           "tempo_minimo_volta_s": tempo_minimo_s, "media_n": media_n}
        # atalhos F1-F12: mapeamento opcional tecla -> piloto_id (persistido em config)
        try:
            self.atalhos_teclas = dict(self.config.get("atalhos_teclas") or {})
        except Exception:
            self.atalhos_teclas = {}
        self.motor = MotorCorrida(
            banco=self.banco, sessao_id=self.sessao_id,
            tempo_minimo_volta_us=int(tempo_minimo_s * 1_000_000),
            on_rejeicao=self._on_rejeicao,
            relogio_sessao=self._tempo_sessao_us,
            resolver_piloto=self._resolver_transponder)
        # vínculos transponder -> piloto (todos os cadastrados no Admin)
        vinculos = [(int(t["codigo"]), int(t["piloto_id"]))
                    for t in self.banco.listar_transponders()]
        if not vinculos:
            vinculos = list(CADASTRO_TRANSPONDERS.items())
        # check-in do gerente: se houver pilotos confirmados, só eles entram
        if self.presentes:
            vinculos = [(c, p) for c, p in vinculos if p in self.presentes]
        for codigo, piloto_id in vinculos:
            self.motor.registrar_transponder(codigo, piloto_id)
        for piloto_id in {pid for _, pid in vinculos}:
            self.motor.vincular_piloto(piloto_id, self._piloto_nome(piloto_id))
        # Todos os pilotos do evento entram no motor, mesmo sem transponder:
        # sem isso os atalhos F1..F12 só funcionavam para quem tinha
        # transponder e esses pilotos não apareciam na "Classificação ao vivo".
        # Regra: se há check-in, entram os presentes; senão, todos os ativos
        # (mesma regra usada pela lista de atalhos no painel do operador).
        try:
            todos = self.listar_pilotos()
        except Exception:
            todos = []
        if self.presentes:
            ids_sessao = [p["id"] for p in todos if p["id"] in self.presentes]
        else:
            ids_sessao = [p["id"] for p in todos if p.get("ativo", True)]
        for piloto_id in ids_sessao:
            if piloto_id not in self.motor._pilotos:
                self.motor.vincular_piloto(piloto_id, self._piloto_nome(piloto_id))
        log.info("sessão %s (%s): %d vínculo(s) transponder->piloto, %d piloto(s) no motor",
                 self.sessao_id[:8], tipo, len(vinculos), len(self.motor._pilotos))
        self.motor.iniciar(TipoSessao(tipo))
        self.som.iniciada(tipo)
        # simulador de CTAD: começa a emitir passagens junto com a sessão
        if hasattr(self.driver, "armar_replay"):
            self.driver.armar_replay()
        if tipo == "corrida" and self.voz_contagem_ativa():
            self.som.anunciar_largada()
        self.contadores = {"passings_validos": 0, "ghost_laps": 0, "gaps": 0,
                           "sem_piloto": 0}
        # cronômetro da sessão: começa no "Iniciar sessão" para TODO tipo
        # (treino/classificação/corrida) — a largada só redefine na corrida.
        self.inicio_sessao_us = agora_monotonic_us()
        self._tempo_final_s = None
        self._grace_ativo = False
        self._grace_anunciado_esgotado = False
        self._grace_pilotos_pendentes = set()
        self._grace_finalizados = set()
        self._grace_todos_anunciado = False
        self._pausa_inicio_us = None
        self._pausado_total_us = 0
        self.pausado = False
        self._cancelar_regressiva()
        self._cancelar_largada()
        # recordes para a locução (base = histórico já gravado) e anúncio periódico
        self._recorde_pista_us = self.banco.melhor_volta_pista_us()
        self._recorde_pessoal = self.banco.melhores_por_piloto()
        self._ultima_leitura_voltas = 0
        self._iniciar_anuncios()
        self.publicar("sessao", {"id": self.sessao_id, "estado": self.motor.estado.value,
                                 "tipo": tipo, "simulacao": self.sessao_simulacao,
                                 "tempo_s": 0.0, "restante_s": None,
                                 "pausada": False})
        # reset dos paineis: publica classificacao/voltas zeradas para que operador
        # e telao limpem a tabela da sessao anterior assim que a nova inicia
        try:
            self.publicar("classificacao", {"linhas": self._classificacao()}, registrar=False)
        except Exception:
            pass
        try:
            self.publicar("voltas", self.dados_voltas(), registrar=False)
        except Exception:
            pass
        return True

    def _resolver_transponder(self, transponder: int):
        """Resolve transponder -> (piloto_id, nome) para o motor da sessão."""
        piloto = self.banco.piloto_do_transponder(transponder) if self.banco else None
        return (piloto.id, piloto.nome) if piloto else None

    def _iniciar_anuncios(self):
        """(Re)inicia a tarefa que lê as posições em intervalos configurados."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._task_posicoes is None or self._task_posicoes.done():
            self._task_posicoes = asyncio.create_task(self._loop_posicoes())

    # ------------------------------------------------- tick do cronômetro
    def iniciar_tick_sessao(self):
        """Inicia o envio periódico do estado do cronômetro para as janelas.

        O WebView2 freia timers de janelas em segundo plano; quando o telão
        (2ª tela) abre, o painel do operador deixava de animar o relógio.
        Com o servidor empurrando o tempo a cada 0,5 s, o display continua
        correto independentemente do timer local.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._task_tick is None or self._task_tick.done():
            self._task_tick = asyncio.create_task(self._loop_tick_sessao())

    async def _loop_tick_sessao(self):
        try:
            while True:
                await asyncio.sleep(0.5)
                if not self.motor or not self.sessao_id:
                    continue
                estado = self.motor.estado.value
                if estado in ("parado", "finalizado"):
                    continue
                self.publicar("sessao", {
                    "id": self.sessao_id, "estado": estado,
                    "tipo": self.motor.tipo.value if self.motor.tipo else None,
                    "simulacao": self.sessao_simulacao,
                    "pausada": self.pausado,
                    "tempo_s": self.tempo_sessao_s(),
                    "restante_s": self.restante_sessao_s(),
                    "grace": bool(self._grace_ativo),
                }, registrar=False)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning("loop tick sessão encerrado: %s", e)
        except Exception as e:
            log.debug("tick da sessão encerrado: %s", e)

    def _posicoes_durante_ok(self) -> bool:
        """Pode anunciar posições DURANTE a sessão?

        Regra de ouro: no TREINO nunca. Em classificação/corrida, depende do
        checkbox "durante" correspondente (Admin → Voz & Som).
        """
        if not self.motor:
            return False
        if self.motor.tipo == TipoSessao.TREINO:
            return False
        cfg = self._cfg_som()
        if self.motor.tipo == TipoSessao.CLASSIFICACAO:
            return bool(cfg.get("anunciar_posicoes_classificacao_durante", True))
        # corrida (e fases de campeonato, que correm como corrida)
        return bool(cfg.get("anunciar_posicoes_corrida_durante", True))

    def _posicoes_depois_ok(self, tipo: str) -> bool:
        """Pode anunciar posições DEPOIS que a sessão termina?

        No treino nunca; nos demais, só com o checkbox "depois" ligado
        (padrão DESLIGADO — "não anunciar ao final" salvo configurar).
        """
        if tipo == "treino":
            return False
        cfg = self._cfg_som()
        if tipo == "classificacao":
            return bool(cfg.get("anunciar_posicoes_classificacao_depois", False))
        return bool(cfg.get("anunciar_posicoes_corrida_depois", False))

    async def _loop_posicoes(self):
        proximo = None
        try:
            while self.motor and self.motor.estado.value not in ("parado", "finalizado"):
                # treino: nunca; demais: só com o checkbox "durante" ligado
                if not self._posicoes_durante_ok():
                    proximo = None
                    await asyncio.sleep(2)
                    continue
                intervalo = float(self._cfg_som().get("intervalo_posicoes") or 0)
                if intervalo <= 0:
                    proximo = None
                    await asyncio.sleep(2)
                    continue
                if proximo is None:
                    proximo = time.monotonic() + intervalo
                await asyncio.sleep(1)
                if self.pausado:
                    proximo = time.monotonic() + intervalo
                    continue
                if time.monotonic() >= proximo:
                    self._anunciar_posicoes()
                    proximo = time.monotonic() + intervalo
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning("loop de anúncios de posição encerrado: %s", e)

    def _anunciar_posicoes(self, manual: bool = False) -> int:
        if not self.motor:
            return 0
        # anúncio automático respeita a regra por tipo de sessão;
        # o botão manual do Admin (manual=True) fala sempre que pedido
        if not manual and not self._posicoes_durante_ok():
            return 0
        linhas = [l for l in self.motor.classificacao() if l.voltas > 0]
        if not linhas:
            return 0
        topo = max(1, int(self._cfg_som().get("posicoes_topo") or 3))
        partes = [f"{l.posicao}º {self._nome_falado(l.piloto_id)}"
                  for l in linhas[:topo]]
        self.som.falar("posicoes", lista=", ".join(partes))
        return len(partes)

    def anunciar_posicoes(self) -> Dict:
        """Leitura de posição sob demanda (botão do Admin)."""
        if not self.motor:
            return {"ok": False, "erro": "nenhuma sessão ativa"}
        n = self._anunciar_posicoes(manual=True)
        if not n:
            return {"ok": False, "erro": "ainda não há voltas para anunciar"}
        return {"ok": True, "pilotadas": n}

    def largada(self) -> bool:
        if not self.motor:
            return False
        try:
            self.motor.largada()
            self.inicio_sessao_us = agora_monotonic_us()
            self._tempo_final_s = None
            self._pausa_inicio_us = None
            self._pausado_total_us = 0
            self.pausado = False
            self.publicar("sessao", {"id": self.sessao_id, "estado": "correndo",
                                     "simulacao": self.sessao_simulacao,
                                     "tempo_s": self.tempo_sessao_s(),
                                     "restante_s": self.restante_sessao_s(),
                                     "pausada": False, "grace": False})
            return True
        except RuntimeError:
            return False

    def marcar_gato(self, piloto_id: int, numero_volta=None) -> bool:
        if not self.motor:
            return False
        ok = self.motor.marcar_suspeita(piloto_id, numero_volta)
        if ok:
            self.publicar("admin", {"msg": "volta marcada como suspeita ('gato')"})
            self.som.gato()
            self.publicar("classificacao", {"linhas": self._classificacao()})
        return ok

    def desmarcar_gato(self, piloto_id: int, numero_volta=None) -> bool:
        if not self.motor:
            return False
        ok = self.motor.desmarcar_suspeita(piloto_id, numero_volta)
        if ok:
            self.publicar("classificacao", {"linhas": self._classificacao()})
        return ok

    def apagar_volta(self, piloto_id: int, numero_volta=None) -> bool:
        if not self.motor:
            return False
        ok = self.motor.apagar_volta(piloto_id, numero_volta)
        if ok:
            self.publicar("admin", {"msg": "volta apagada (ação administrativa)"})
            self.publicar("classificacao", {"linhas": self._classificacao()})
        return ok

    def pausar(self, pausar: bool) -> bool:
        if not self.motor:
            return False
        # pausa durante a contagem regressiva: encerra a largada (o motor segue
        # armado, então "Largar" pode ser disparado de novo)
        if pausar and self._largada and self._largada.get("ativa"):
            self._cancelar_largada()
            self._publicar_semaforo({"fase": "vermelho", "acesas": 0, "numero": None,
                                     "restante_ms": 0, "total_ms": 0})
        # congela/retoma o cronômetro da sessão junto com a pausa
        agora = agora_monotonic_us()
        if pausar and not self.pausado:
            self._pausa_inicio_us = agora
        elif not pausar and self.pausado and self._pausa_inicio_us is not None:
            self._pausado_total_us += agora - self._pausa_inicio_us
            self._pausa_inicio_us = None
        self.pausado = pausar
        if pausar:
            self.som.pausada()
        else:
            self.som.retomada()
        self.publicar("sessao", {"id": self.sessao_id,
                                 "estado": "pausada" if pausar else "retomada",
                                 "simulacao": self.sessao_simulacao,
                                 "tempo_s": self.tempo_sessao_s(),
                                 "restante_s": self.restante_sessao_s(),
                                 "pausada": self.pausado})
        return True

    def _tempo_sessao_us(self) -> Optional[int]:
        """Cronômetro da sessão em microssegundos (sem pausas)."""
        s = self.tempo_sessao_s()
        return None if s is None else int(s * 1_000_000)

    def tempo_sessao_s(self) -> Optional[float]:
        """Cronômetro da sessão em segundos (desconta pausas; congela ao fim)."""
        if self._tempo_final_s is not None:
            return self._tempo_final_s
        if not self.inicio_sessao_us:
            return None
        fim = self._pausa_inicio_us if self.pausado and self._pausa_inicio_us else agora_monotonic_us()
        return max(0.0, (fim - self.inicio_sessao_us - self._pausado_total_us) / 1e6)

    def restante_intervalo_s(self) -> Optional[float]:
        """Tempo restante da regressiva do intervalo (None fora de intervalo)."""
        if not self._regressiva:
            return None
        decorrido = self.tempo_sessao_s()
        if decorrido is None:
            return float(self._regressiva["dur_s"])
        return max(0.0, float(self._regressiva["dur_s"]) - decorrido)

    def criterio_por_tempo(self) -> bool:
        """True quando a sessão atual é por tempo (duração), não por voltas."""
        crit = str(self.parametros.get("criterio") or "").strip().lower()
        return crit.startswith("tempo")

    def _publicar_sessao_grace(self):
        """Publica um evento 'sessao' com restante_s = carência restante."""
        try:
            dur_min = float(self.parametros.get("duracao") or 0)
        except (TypeError, ValueError):
            dur_min = 0
        dur_total = dur_min * 60.0
        tempo_extra = float(self.tempo_terminar_s())
        decorrido = self._tempo_real_s() or dur_total
        restante = max(0.0, dur_total + tempo_extra - decorrido)
        estado = self.motor.estado.value if self.motor else "correndo"
        self.publicar("sessao", {
            "id": self.sessao_id,
            "estado": estado,
            "tipo": self.motor.tipo.value if self.motor and self.motor.tipo else None,
            "simulacao": self.sessao_simulacao,
            "pausada": bool(self.pausado),
            "tempo_s": dur_total,
            "restante_s": restante,
            "grace": True,
        }, registrar=False)

    def _iniciar_grace(self):
        """Inicia a carência (Tempo para terminar): anuncia tempo esgotado,
        congela o cronômetro da prova em dur_total e abre a janela de finalização."""
        if self._grace_ativo:
            return
        self._grace_ativo = True
        self._grace_anunciado_esgotado = True
        self._grace_finalizados = set()
        self._grace_todos_anunciado = False
        # congela o tempo da prova no instante da expiração (não conta a carência)
        try:
            dur_min = float(self.parametros.get("duracao") or 0)
        except (TypeError, ValueError):
            dur_min = 0
        dur_total = dur_min * 60.0
        if dur_total > 0 and self._tempo_final_s is None:
            self._tempo_final_s = dur_total
        if self.motor is not None:
            try:
                self._grace_pilotos_pendentes = set(int(pid) for pid in self.motor._pilotos.keys())
            except Exception:
                self._grace_pilotos_pendentes = set()
        else:
            self._grace_pilotos_pendentes = set()
        try:
            tempo_extra = float(self.tempo_terminar_s())
            self.som.falar("tempo_esgotado", n=int(tempo_extra))
        except Exception:
            pass
        self.publicar("admin", {"msg": "tempo esgotado — aguardando voltas finais"})
        # publica sessão para o telão/operador trocarem o relógio para a carência
        self._publicar_sessao_grace()

    def _tempo_real_s(self) -> Optional[float]:
        """Tempo real decorrido da sessão (ignora congelamento), para a carência."""
        if not self.inicio_sessao_us:
            return None
        fim = self._pausa_inicio_us if self.pausado and self._pausa_inicio_us else agora_monotonic_us()
        return max(0.0, (fim - self.inicio_sessao_us - self._pausado_total_us) / 1e6)
        """Publica um evento 'sessao' com restante_s = carência restante, para
        o telão/operador trocarem o relógio para a contagem da carência."""
        try:
            dur_min = float(self.parametros.get("duracao") or 0)
        except (TypeError, ValueError):
            dur_min = 0
        dur_total = dur_min * 60.0
        tempo_extra = float(self.tempo_terminar_s())
        decorrido = self.tempo_sessao_s() or dur_total
        restante = max(0.0, dur_total + tempo_extra - decorrido)
        estado = self.motor.estado.value if self.motor else "correndo"
        self.publicar("sessao", {
            "id": self.sessao_id,
            "estado": estado,
            "tempo_s": dur_total,
            "pausada": bool(self.pausado),
            "restante_s": restante,
        })

    def _processar_volta_grace(self, piloto_id: int):
        """Chamado quando um piloto conclui uma volta durante a carência:
        anuncia o piloto e, se todos concluíram, anuncia o fim."""
        # ativa a carência sob demanda (caso a volta chegue antes do 1º poll)
        if not self._grace_ativo and self.criterio_por_tempo():
            try:
                dur_min = float(self.parametros.get("duracao") or 0)
            except (TypeError, ValueError):
                dur_min = 0
            if dur_min > 0:
                decorrido = self.tempo_sessao_s()
                if decorrido is not None and decorrido > dur_min * 60.0:
                    self._iniciar_grace()
        if not self._grace_ativo:
            return
        if piloto_id is None:
            return
        pid = int(piloto_id)
        if pid not in self._grace_pilotos_pendentes:
            return
        if pid in self._grace_finalizados:
            return
        self._grace_finalizados.add(pid)
        nome = self._nome_falado(pid)
        try:
            self.som.falar("piloto_finalizou", nome=nome)
        except Exception:
            pass
        self._publicar_sessao_grace()
        # se todos os pendentes concluíram, anuncia o fim e finaliza
        if (self._grace_pilotos_pendentes and
                self._grace_finalizados >= self._grace_pilotos_pendentes):
            self._anunciar_todos_finalizados()

    def _anunciar_todos_finalizados(self):
        if self._grace_todos_anunciado:
            return
        self._grace_todos_anunciado = True
        # toca o bip de finalização primeiro
        try:
            self.som.bip_finalizacao()
        except Exception:
            pass
        try:
            self.som.falar("todos_finalizaram")
        except Exception:
            pass
        # anuncia a qualificação (se habilitada) — finalizar() fala a frase final + posições
        if self.motor is not None and getattr(self.motor, "estado", None) is not None \
                and str(self.motor.estado.value) != "finalizado":
            self.finalizar(tocar_beep=False)

    def restante_sessao_s(self) -> Optional[float]:
        """Regressiva do cronômetro da sessão (None quando o relógio conta pra cima).

        · intervalo do campeonato  → tempo restante do intervalo;
        · sessão/corrida por tempo → duração (min) menos o tempo já decorrido;
          após expirar a duração, mantém o cronômetro rodando por tempo_terminar_s
          para permitir concluir a volta em andamento;
        · por voltas ou finalizada → None (o display segue contando pra cima).
        """
        if self._regressiva:
            return self.restante_intervalo_s()
        # sessão finalizada: sem regressiva
        if self.motor is None or (self.motor is not None and str(self.motor.estado.value) == "finalizado"):
            return None
        if not self.criterio_por_tempo():
            return None
        try:
            dur_min = float(self.parametros.get("duracao") or 0)
        except (TypeError, ValueError):
            return None
        if dur_min <= 0:
            return None
        decorrido = self._tempo_real_s()
        if decorrido is None:
            return None
        dur_total = dur_min * 60.0
        tempo_extra = float(self.tempo_terminar_s())
        # duração principal ainda não expirou
        if decorrido < dur_total:
            return max(0.0, dur_total - decorrido)
        # carência: duração expirou, aguarda tempo_extra para concluir voltas
        if not self._grace_ativo:
            self._iniciar_grace()
        if decorrido < dur_total + tempo_extra:
            return max(0.0, dur_total + tempo_extra - decorrido)
        # tempo extra acabou → anuncia (se ainda não) e finaliza
        if not self._grace_todos_anunciado:
            self._anunciar_todos_finalizados()
        if not self.pausado and self.motor is not None \
                and str(self.motor.estado.value) != "finalizado":
            log.info("tempo de terminar expirado; finalizando sessão automaticamente")
            self.finalizar()
            return 0.0
        return 0.0

    def _cancelar_regressiva(self):
        self._regressiva = None
        if self._task_regressiva and not self._task_regressiva.done():
            self._task_regressiva.cancel()
        self._task_regressiva = None

    def _cancelar_largada(self):
        """Encerra a contagem regressiva da largada, se houver."""
        self._largada = None
        if self._task_largada and not self._task_largada.done():
            self._task_largada.cancel()
        self._task_largada = None

    def iniciar_largada(self, contador_s=None, contador_ms=None) -> Dict:
        """Inicia a contagem regressiva (ou larga direto quando o tempo é 0).

        O tempo vem de ``contador_ms``, de ``contador_s`` ou das Configurações.
        A linha do tempo (luzes, números, bipes e voz) é comandada pelo loop
        preciso ``_loop_largada_preciso`` e publicada como eventos ``semaforo``.
        """
        if not self.motor or self.motor.estado.value != "largada":
            raise ValueError("não é possível largar sem uma corrida armada")
        if self._largada and self._largada.get("ativa"):
            raise ValueError("a contagem da largada já está rodando")

        if contador_ms is not None:
            dur_ms = max(0, min(120_000, int(contador_ms)))
        elif contador_s is not None:
            dur_ms = max(0, min(120_000, int(contador_s) * 1000))
        else:
            dur_ms = self.contador_s() * 1000

        self._cancelar_largada()

        self._largada = {
            "dur_ms": dur_ms,
            "inicio_us": 0,
            "restante_ms": dur_ms,
            "ativa": True,
        }
        # publica já o estado inicial (telão/operador não "piscam" até o loop)
        self._publicar_semaforo({"fase": "vermelho", "acesas": 0, "numero": None,
                                 "restante_ms": dur_ms, "total_ms": dur_ms,
                                 "decorrido_ms": 0})

        if dur_ms == 0:
            self._disparar_largada_precisa()
            return {"ok": True, "contador_s": 0, "contador_ms": 0, "imediata": True}

        self._task_largada = asyncio.create_task(self._loop_largada_preciso())
        return {"ok": True, "contador_s": dur_ms // 1000,
                "contador_ms": dur_ms, "imediata": False}

    def _resumo_largada(self) -> Dict:
        if not self._largada:
            return {"restante": 0, "restante_ms": 0, "total": 0, "total_ms": 0}
        return {
            "restante": int(self._largada.get("restante_ms", 0) // 1000),
            "restante_ms": int(self._largada.get("restante_ms", 0)),
            "total": int(self._largada.get("dur_ms", 0) // 1000),
            "total_ms": int(self._largada.get("dur_ms", 0)),
        }

    @staticmethod
    def _eventos_largada(total_ms: int):
        """Eventos (ms relativo ao início, ação) da narração dos 5 s finais.

        Cada número falado acende uma luz vermelha a mais (5→1 = 1→5 luzes);
        se a contagem for menor que 5 s, só os números que couberem são narrados.
        """
        eventos = []
        for n in range(5, 0, -1):
            t = total_ms - n * 1000
            if t >= 0:
                eventos.append((t, f"narracao_{n}"))
        return eventos

    @staticmethod
    def _calcular_luzes_acesas_ms(decorrido_ms: float, total_ms: int) -> int:
        """Quantas luzes vermelhas devem estar acesas (0..5).

        Acendem uma a uma nos 5 segundos finais (5 → 1 = 1 → 5 luzes).
        """
        restante_ms = total_ms - decorrido_ms
        if restante_ms <= 0 or restante_ms > 5000:
            return 0
        return max(1, min(5, 6 - int(math.ceil(restante_ms / 1000.0))))

    @staticmethod
    def _fase_atual_largada(decorrido_ms: float, total_ms: int) -> str:
        return "verde" if decorrido_ms >= total_ms else "vermelho"

    def _executar_acao_largada(self, acao: str, restante_ms: float, total_ms: int):
        """Toca o áudio de um evento da contagem (a luz é publicada pelo loop)."""
        if not acao.startswith("narracao_"):
            return
        try:
            n = int(acao.split("_", 1)[1])
        except (IndexError, ValueError):
            return
        # bip de marcação sempre toca; a narração só com a voz de contagem ligada
        self.som.bip_contagem()
        if self.voz_contagem_ativa():
            self.som.falar("contagem", n=n)

    async def _loop_largada_preciso(self):
        """Linha do tempo da largada com precisão de milissegundos.

        Não usa ``sleep(1)`` (que acumula drift): recalcula o tempo decorrido a
        cada iteração e dorme apenas até o próximo evento (máx. 100 ms, para o
        relógio da interface acompanhar).
        """
        cfg = self._largada
        if not cfg:
            return
        total_ms = int(cfg["dur_ms"])
        inicio_us = agora_monotonic_us()
        cfg["inicio_us"] = inicio_us
        eventos = self._eventos_largada(total_ms)
        idx = 0
        try:
            while self._largada is cfg and cfg.get("ativa"):
                decorrido_ms = (agora_monotonic_us() - inicio_us) / 1000.0
                restante_ms = max(0.0, total_ms - decorrido_ms)
                cfg["restante_ms"] = int(restante_ms)

                # dispara (com o áudio) os eventos cujo tempo já chegou
                while idx < len(eventos) and decorrido_ms >= eventos[idx][0]:
                    self._executar_acao_largada(eventos[idx][1], restante_ms, total_ms)
                    idx += 1

                if decorrido_ms >= total_ms:
                    self._disparar_largada_precisa()
                    return

                numero = None
                if restante_ms > 0:
                    n = int(math.ceil(restante_ms / 1000.0))
                    if n <= 5:
                        numero = n
                self._publicar_semaforo({
                    "fase": self._fase_atual_largada(decorrido_ms, total_ms),
                    "acesas": self._calcular_luzes_acesas_ms(decorrido_ms, total_ms),
                    "numero": numero,
                    "restante_ms": int(restante_ms),
                    "total_ms": total_ms,
                    "decorrido_ms": int(decorrido_ms),
                })

                if idx < len(eventos):
                    espera_ms = min(100.0, max(1.0, eventos[idx][0] - decorrido_ms))
                else:
                    espera_ms = 100.0
                await asyncio.sleep(espera_ms / 1000.0)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("loop da largada encerrado: %s", e)

    def _disparar_largada_precisa(self):
        """Larga no instante exato: fase verde + bip forte (sem "Vai!")."""
        self._largada = None
        self._task_largada = None
        ok = False
        if self.motor and self.motor.estado.value == "largada":
            try:
                self.motor.largada()
                ok = True
            except RuntimeError as e:
                log.warning("largada recusada pelo motor: %s", e)
        if not ok:
            self._publicar_semaforo({"fase": "vermelho", "acesas": 5, "numero": None,
                                     "restante_ms": 0, "total_ms": 0})
            return
        self.inicio_sessao_us = agora_monotonic_us()
        self._tempo_final_s = None
        self._pausa_inicio_us = None
        self._pausado_total_us = 0
        self.pausado = False
        # bip forte e alto no verde — sinal sonoro da largada (sem locução)
        self.som.bip_largada()
        self.publicar("sessao", {"id": self.sessao_id, "estado": "correndo",
                                 "simulacao": self.sessao_simulacao,
                                 "tempo_s": self.tempo_sessao_s(),
                                 "restante_s": self.restante_sessao_s(),
                                 "pausada": False})
        self._publicar_semaforo({"fase": "verde", "acesas": 0, "numero": None,
                                 "restante_ms": 0, "total_ms": 0})

    async def _loop_regressiva(self, indice: int, proxima_rotulo: str):
        """Avisa o fim do intervalo (avanço continua manual)."""
        try:
            avisado = False
            while (self.campeonato_ativo and self._regressiva
                   and self.campeonato_ativo.get("indice") == indice):
                await asyncio.sleep(1)
                if not (self.campeonato_ativo and self._regressiva
                        and self.campeonato_ativo.get("indice") == indice):
                    break
                restante = self.restante_intervalo_s()
                if restante is not None and restante <= 0 and not avisado:
                    avisado = True
                    msg = "Fim do intervalo!"
                    if proxima_rotulo:
                        msg += f" Preparar para {proxima_rotulo}."
                    try:
                        self.anunciar_texto(msg)
                    except Exception as e:
                        log.warning("aviso de fim de intervalo falhou: %s", e)
                    self.publicar("campeonato", {
                        "msg": msg + " Avance manualmente para a próxima etapa.",
                        "estado": self.campeonato_estado()})
                    break
        except asyncio.CancelledError:
            pass

    def finalizar(self, tocar_beep: bool = True) -> bool:
        if not self.motor:
            return False
        # 1) congela o cronômetro ANTES de tudo: o evento de fim já sai com o
        #    tempo final e nenhum tick posterior volta a avançar o relógio.
        if self._tempo_final_s is None:
            self._tempo_final_s = self.tempo_sessao_s()
        # encerra a carência (se ativa) sem reanunciar
        self._grace_ativo = False
        self._grace_todos_anunciado = True
        # marca o motor como finalizado SEM tocar o banco (persistência vai
        # para a thread de fundo, para não atrasar o envio do fim de prova)
        from nucleo.modelos import EstadoSessao as _ES
        self.motor.estado = _ES.FINALIZADO
        # simulador de CTAD: corta a reprodução junto com a sessão
        if hasattr(self.driver, "parar_replay"):
            self.driver.parar_replay()
        self.pausado = False
        self._pausa_inicio_us = None
        self._cancelar_regressiva()
        self._cancelar_largada()
        # Capturamos todas as referências e calculamos a classificação antes de
        # publicar os eventos finais. campeonato_proxima() pode trocar self.motor
        # e self.sessao_id logo depois desta função; a sessão encerrada precisa
        # continuar sendo usada pela persistência, pelo áudio e pelos resultados.
        motor_finalizado = self.motor
        sessao_id_final = self.sessao_id
        simulacao_final = self.sessao_simulacao
        tipo_motor = ((motor_finalizado.tipo or "").value
                      if motor_finalizado and motor_finalizado.tipo else "")
        classificacao_final = self._classificacao()
        config_final = dict(self.config)

        # 2) publica o FIM antes de qualquer tarefa de fundo. O cronômetro fica
        # congelado imediatamente nas interfaces.
        self.publicar("sessao", {"id": sessao_id_final, "estado": "finalizado",
                                 "simulacao": simulacao_final,
                                 "tempo_s": self.tempo_sessao_s(),
                                 "restante_s": None,
                                 "pausada": False})
        # 3) publique imediatamente o snapshot final da classificação e das
        #    voltas. Persistência, locução e auto-upload ficam em fundo; os
        #    monitores não podem esperar essa thread para mostrar os resultados.
        self.publicar("classificacao", {"linhas": classificacao_final}, registrar=False)
        self.publicar("voltas", self.dados_voltas(), registrar=False)
        # 4) o aviso sonoro sai agora, no clique, sem esperar persistência nem
        #    upload. Uma thread daemon pode terminar (ou ser atrasada) antes de
        #    winsound e o locutor começarem — o operador ouviria silêncio.
        inverter_grid = bool(config_final.get("inverter_grid", False))
        grid_ordenado = None
        resultados = None
        if tipo_motor != "treino":
            if tipo_motor == "classificacao":
                anunciar_depois = bool((config_final.get("som") or {}).get(
                    "anunciar_posicoes_classificacao_depois", False))
            else:
                anunciar_depois = bool((config_final.get("som") or {}).get(
                    "anunciar_posicoes_corrida_depois", False))
            if anunciar_depois:
                grid_ordenado = ([c["posicao"] for c in classificacao_final]
                                 if classificacao_final else None)
                resultados = classificacao_final[:] if classificacao_final else None
        try:
            self.som.finalizada(
                tipo_motor,
                grid_ordenado=grid_ordenado,
                grid_invertido=inverter_grid,
                resultados=resultados,
                tocar_beep=tocar_beep,
            )
        except Exception as e:
            log.warning("anúncio de fim de sessão falhou: %s", e)
        # O callback volta ao loop asyncio antes de publicar eventos secundários;
        # asyncio.Queue não é thread-safe e publicar diretamente da thread poderia
        # perder o evento.
        try:
            loop_eventos = asyncio.get_running_loop()
        except RuntimeError:
            loop_eventos = None
        def publicar_fundo(tipo: str, dados: Dict, registrar: bool = True):
            """Agenda publicações no loop asyncio a partir de uma thread."""
            if loop_eventos and not loop_eventos.is_closed():
                loop_eventos.call_soon_threadsafe(
                    self.publicar, tipo, dados, registrar)

        def _tarefa_fundo():
            # Persistência usa o motor e a sessão que acabaram de ser fechados,
            # nunca os objetos que uma etapa seguinte possa instalar em self.
            try:
                if motor_finalizado:
                    motor_finalizado._persistir_estado(fechar=True)
            except Exception as e:
                log.warning("persistência do fechamento falhou: %s", e)
            # auto-upload (Fase 3), também referindo a sessão capturada.
            if (config_final.get("auto_upload") and self.sincronizador.configurado
                    and not simulacao_final and sessao_id_final):
                try:
                    payload = self.sincronizador.sessao_para_upload(
                        sessao_id_final, f"sessao_{sessao_id_final[:8]}")
                    self.sincronizador.enfileirar(payload)
                    publicar_fundo("sync", {"msg": "sessão enfileirada para o CTAD (auto-upload)"})
                except Exception as e:
                    log.warning("auto-upload falhou: %s", e)
        import threading
        threading.Thread(target=_tarefa_fundo, daemon=True).start()
        return True

    # ---------------------------------------------------------------- gerente de pista
    #: valores de estado da pista aceitos pelo gerente
    BANDEIRAS = ("verde", "amarela", "vermelha", "fechada")

    def estado_pista(self) -> Dict:
        return {"bandeira": self.bandeira, "motivo": self.bandeira_motivo}

    # ----- traçado da pista (editor de traçado) -----
    def listar_pistas_ui(self) -> List[Dict]:
        return [{"id": r["id"], "nome": r["nome"], "ativa": bool(r["ativa"]),
                 "comprimento_m": r["comprimento_m"],
                 "tem_tracado": bool(r["tem_tracado"])}
                for r in self.banco.listar_pistas()]

    def tracado_pista(self) -> Optional[Dict]:
        """Traçado da pista ativa (None se ainda não desenhado)."""
        row = self.banco.pista_ativa()
        if not row or not row["tracado"]:
            return None
        try:
            tr = json.loads(row["tracado"])
        except (TypeError, ValueError):
            return None
        if not isinstance(tr, dict):
            return None
        tr["pista_id"] = row["id"]
        tr["pista_nome"] = row["nome"]
        tr["comprimento_m"] = row["comprimento_m"]
        return tr

    def salvar_tracado_pista(self, pista_id: int, tracado: Dict) -> Dict:
        if not isinstance(tracado, dict) or not tracado.get("pontos"):
            raise ValueError("traçado vazio — desenhe ao menos dois pontos")
        comp = tracado.get("comprimento_m")
        try:
            comp = float(comp) if comp else None
        except (TypeError, ValueError):
            comp = None
        self.banco.salvar_tracado_pista(int(pista_id), json.dumps(tracado), comp)
        # efêmero: só para as interfaces ao vivo (não polui o log "Recente")
        self.publicar("tracada", {"tracada": self.tracado_pista()}, registrar=False)
        return {"ok": True, "tracada": self.tracado_pista()}

    def criar_pista_ui(self, nome: str) -> Dict:
        nome = (nome or "").strip() or "Pista"
        pid = self.banco.criar_pista(nome)
        return {"ok": True, "pista_id": pid}

    def ativar_pista(self, pista_id: int) -> Dict:
        if not self.banco.buscar_pista(int(pista_id)):
            raise ValueError("pista inexistente")
        self.banco.definir_pista_ativa(int(pista_id))
        self.publicar("tracada", {"tracada": self.tracado_pista()}, registrar=False)
        return {"ok": True, "tracada": self.tracado_pista()}

    def _comprimento_pista_m(self) -> Optional[float]:
        row = self.banco.pista_ativa()
        if row and row["comprimento_m"]:
            return float(row["comprimento_m"])
        return None

    def definir_bandeira(self, cor: str, motivo: str = "") -> Dict:
        """Define a bandeira/estado da pista (controle do gerente)."""
        cor = (cor or "").strip().lower()
        if cor not in self.BANDEIRAS:
            raise ValueError("bandeira inválida — use verde, amarela, vermelha ou fechada")
        self.bandeira = cor
        self.bandeira_motivo = (motivo or "").strip()
        self.publicar("bandeira", self.estado_pista())
        if cor == "vermelha":
            self.publicar("aviso", {"msg": "bandeira vermelha — pista fechada pelo gerente"})
        elif cor == "fechada":
            self.publicar("aviso", {"msg": "pista fechada pelo gerente"})
        return {"ok": True, **self.estado_pista()}

    # ----- check-in dos pilotos -----
    def _carregar_checkin(self):
        try:
            ids = self.config.get("checkin") or []
            self.presentes = {int(i) for i in ids}
        except (TypeError, ValueError):
            self.presentes = set()

    def _salvar_checkin(self):
        cfg = carregar_config()
        cfg["checkin"] = sorted(self.presentes)
        salvar_config(cfg)
        self.config = cfg

    def listar_presentes(self) -> List[int]:
        return sorted(self.presentes)

    def definir_presente(self, piloto_id: int, presente: bool) -> Dict:
        try:
            piloto_id = int(piloto_id)
        except (TypeError, ValueError):
            raise ValueError("piloto inválido")
        if presente:
            self.presentes.add(piloto_id)
        else:
            self.presentes.discard(piloto_id)
        self._salvar_checkin()
        self.publicar("checkin", {"presentes": self.listar_presentes()})
        return {"ok": True, "presentes": self.listar_presentes()}

    def definir_presentes(self, ids) -> Dict:
        try:
            self.presentes = {int(i) for i in (ids or [])}
        except (TypeError, ValueError):
            raise ValueError("lista de presentes inválida")
        self._salvar_checkin()
        self.publicar("checkin", {"presentes": self.listar_presentes()})
        return {"ok": True, "presentes": self.listar_presentes()}

    # ----- anúncios do gerente -----
    def anunciar_texto(self, texto: Optional[str] = None,
                       chave: Optional[str] = None) -> Dict:
        """Fala um texto livre (ou uma frase cadastrada) pela locução."""
        if (not texto or not str(texto).strip()) and chave:
            texto = self.som.texto(chave)
        texto = (texto or "").strip()
        if not texto:
            raise ValueError("informe o texto do anúncio")
        falou = False
        if self.som.ativo and self.som.locutor:
            self.som.locutor.falar(texto)
            falou = True
        self.publicar("anuncio", {"texto": texto})
        return {"ok": True, "texto": texto, "falado": falou}

    # ----- volta manual (correção pelo gerente) -----
    def adicionar_volta(self, piloto_id: int, tempo_s: float) -> bool:
        if not self.motor:
            log.warning("volta manual recusada: sem motor de sessão ativo")
            return False
        try:
            tempo_us = int(round(float(tempo_s) * 1_000_000))
        except (TypeError, ValueError):
            return False
        if tempo_us <= 0:
            return False
        ok = self.motor.adicionar_volta(piloto_id, tempo_us)
        if ok:
            self.publicar("admin", {"msg": "volta adicionada manualmente"})
            self.publicar("classificacao", {"linhas": self._classificacao()})
            self.publicar("voltas", self.dados_voltas())
            self._processar_volta_grace(piloto_id)
        return ok

    # ----- volta por atalho F1..F12 -----
    def adicionar_volta_tecla(self, piloto_id: int) -> Dict:
        """Atalho F1..F12 do painel do operador.

        Registra a volta do piloto usando o tempo desde a última volta dele
        (1ª volta: desde o início da sessão). O tempo é calculado no servidor,
        de forma que o atalho funciona igual em qualquer monitor.
        """
        if not self.motor:
            return {"ok": False, "erro": "sem sessão ativa"}
        ja_tinha_abertura = piloto_id in getattr(self.motor, "_abertura_tecla_us", {})
        volta = self.motor.adicionar_volta_por_tecla(piloto_id)
        if volta is None:
            # A primeira tecla é a passagem de abertura; não é erro e não deve
            # gerar evento de volta/classificação nem locução de volta completa.
            if (not ja_tinha_abertura and
                    piloto_id in getattr(self.motor, "_abertura_tecla_us", {})):
                nome = self._piloto_nome(piloto_id)
                self._som_passagem(piloto_id=piloto_id)
                self.publicar("admin", {"msg": f"passagem de {nome} via atalho (volta aberta)"})
                return {"ok": True, "aberta": True, "piloto_id": piloto_id}
            return {"ok": False,
                    "erro": "piloto fora da sessão (confira o check-in) ou tempo inválido"}
        nome = self._piloto_nome(piloto_id)
        log.info("atalho: volta de %s registrada (%.3f s)", nome, volta.tempo_s)
        # Mesmo caminho de uma passagem real: bip (líder x passagem), evento
        # "volta" (usado pelo telão para destacar a linha) e locução/recordes.
        self._som_passagem(piloto_id=piloto_id)
        self.publicar("admin", {"msg": f"volta de {nome} via atalho"})
        self.publicar("volta", {"piloto_id": piloto_id, "nome": nome,
                                "numero": volta.numero, "tempo": float(volta.tempo_s)})
        self.publicar("classificacao", {"linhas": self._classificacao()})
        self.publicar("voltas", self.dados_voltas())
        self._anunciar_volta(volta)
        self._processar_volta_grace(piloto_id)
        return {"ok": True, "tempo_s": float(volta.tempo_s), "tempo": formatar(volta.tempo_us),
                "piloto_id": piloto_id}

    # ----- associação tecla F1..F12 -> piloto -----
    def atalhos(self) -> Dict[str, int]:
        """Mapa tecla (1..12) -> piloto_id das associações manuais."""
        try:
            return {str(k): int(v) for k, v in (self.atalhos_teclas or {}).items()
                    if v is not None and str(v) != ""}
        except Exception:
            return {}

    def definir_atalhos_teclas(self, atalhos: Dict) -> Dict:
        """Persiste a associação manual tecla -> piloto (Admin/Operador)."""
        m: Dict[str, int] = {}
        for k, v in (atalhos or {}).items():
            try:
                tecla = int(k)
                if tecla < 1 or tecla > 12:
                    continue
                if v is None or v == "":
                    continue
                m[str(tecla)] = int(v)
            except Exception:
                continue
        self.atalhos_teclas = m
        # o número do piloto passa a ser o número do F atribuído (F1..F12)
        for pid in set(m.values()):
            self._sincronizar_numero_atalho(pid)
        cfg = dict(self.config)
        cfg["atalhos_teclas"] = m
        self.config = cfg
        salvar_config(cfg)
        self.publicar("atalhos_teclas", {"atalhos": m}, registrar=False)
        return {"ok": True, "atalhos": m}

    def adicionar_volta_por_tecla_mapeada(self, tecla: int) -> Optional[Dict]:
        """Registra a volta do piloto associado à tecla F1..F12."""
        try:
            t = int(tecla)
        except Exception:
            return None
        pid = self.atalhos().get(str(t))
        if pid is None:
            return None
        return self.adicionar_volta_tecla(pid)

    def painel_gerente(self) -> Dict:
        """Pacote completo do gerente: sessão + classificação + pilotos + pista."""
        return {"snapshot": self.snapshot(),
                "pilotos": self.listar_pilotos(),
                "presentes": self.listar_presentes(),
                **self.estado_pista()}

    # ---------------------------------------------------------------- sync (Fase 3)
    def configurar_sync(self, email: str, password: str, pista_id: Optional[str] = None) -> Dict:
        """Configura e testa a conta do CTAD (login real, como o site).

        As credenciais digitadas são persistidas ANTES do teste — assim elas
        não se perdem quando a rede cai ou o login é recusado (o boot tenta
        de novo na próxima abertura). Só liga o sincronizador no teste ok.
        """
        cfg = dict(self.config)
        cfg["email"] = email
        if password:
            cfg["password"] = password
        if pista_id:
            cfg["pistaId"] = pista_id
        self.config = cfg
        salvar_config(cfg)
        cliente = CtadClient(cfg)
        info = cliente.testar_conexao()   # levanta ErroAuth se recusado
        # login ok — liga o sincronizador
        self.sincronizador.cliente = cliente
        self.sincronizador.pista_id = cfg.get("pistaId", "krathus")
        self.publicar("sync", {"msg": f"conectado ao CTAD ({info['nivel']})"})
        return info

    def _cliente_ctad(self):
        """Cliente CTAD logado — reusa o do sincronizador ou loga do config."""
        if self.sincronizador and self.sincronizador.cliente:
            return self.sincronizador.cliente
        cfg = self.config
        if not (cfg.get("email") and cfg.get("password")):
            raise ErroAuth("configure e-mail/senha do CTAD no Admin → Sincronização")
        cliente = CtadClient(cfg)
        cliente.login()
        if self.sincronizador:
            self.sincronizador.cliente = cliente
        return cliente

    def listar_sessoes_ctad(self) -> List[Dict]:
        """Sessões enviadas ao CTAD (publicResumo/baterias) — p/ o simulador.

        As da própria pista vêm primeiro; cada item traz a chave da bateria
        (``key``) usada como alvo do driver simulador.
        """
        cliente = self._cliente_ctad()
        resumos = cliente.rtdb_get("publicResumo/baterias") or {}
        pista = (self.sincronizador.pista_id if self.sincronizador
                 else self.config.get("pistaId", "krathus"))
        sessoes: List[Dict] = []
        for chave, r in resumos.items():
            r = r or {}
            melhor = r.get("melhorVolta") if isinstance(r.get("melhorVolta"), dict) else {}
            sessoes.append({
                "key": chave,
                "sessao": r.get("sessao") or chave,
                "pista": r.get("pistaId") or "",
                "pilotos": r.get("totalPilotos") or 0,
                "melhor": melhor.get("tempo"),
                "melhor_piloto": melhor.get("piloto") or "",
                "podio": r.get("podio") or [],
                "atualizado": r.get("atualizadoEm") or 0,
            })
        # da minha pista primeiro; dentro do grupo, mais recentes primeiro
        sessoes.sort(key=lambda s: (s["pista"] != pista, -s["atualizado"]))
        return sessoes[:200]

    def _nome_sessao_para(self, sessao_id: str) -> str:
        try:
            for s in self.banco.listar_sessoes():
                if s["id"] == sessao_id:
                    tipo = (s["tipo"] or "sessão").capitalize()
                    ini = (s["inicio"] or "")[:16].replace("T", " ")
                    return f"{tipo} {ini}".strip()
        except Exception:
            pass
        return f"sessão {sessao_id[:8]}"

    def previa_sessao(self, sessao_id: str, nome_sessao: Optional[str] = None) -> Dict:
        """Monta o payload de upload SEM enviar (para conferência)."""
        if not sessao_id:
            raise RuntimeError("informe a sessão")
        if self.banco.sessao_e_simulacao(sessao_id):
            raise RuntimeError("sessão de simulação — só para testes/desenvolvimento, "
                               "não é oficial e não vai ao CTAD")
        nome = nome_sessao or self._nome_sessao_para(sessao_id)
        return self.sincronizador.sessao_para_upload(sessao_id, nome)

    def enviar_sessao(self, nome_sessao: Optional[str] = None,
                      sessao_id: Optional[str] = None) -> Dict:
        if not self.sincronizador.configurado:
            raise ErroAuth("sync não configurado — informe e-mail/senha do CTAD")
        alvo = sessao_id or self.sessao_id
        if not alvo:
            raise RuntimeError("nenhuma sessão ativa para enviar")
        if self.banco.sessao_e_simulacao(alvo):
            raise RuntimeError("sessão de simulação — só para testes/desenvolvimento, "
                               "não é oficial e não vai ao CTAD")
        nome = nome_sessao or self._nome_sessao_para(alvo)
        payload = self.sincronizador.sessao_para_upload(alvo, nome)
        self.sincronizador.enfileirar(payload)
        resultado = self.sincronizador.processar()
        self.publicar("sync", {"msg": f"sessão '{nome}' processada: {resultado}"})
        return {"batKey": payload["bateriaKey"], "sessao_id": alvo, **resultado}

    def sync_processar(self) -> Dict:
        if not self.sincronizador.configurado:
            raise ErroAuth("sync não configurado — informe e-mail/senha do CTAD")
        resultado = self.sincronizador.processar()
        self.publicar("sync", {"msg": f"fila processada: {resultado}"})
        return resultado

    def limpar_fila_sync(self) -> int:
        """Remove itens pendentes/com erro da fila (mantém histórico dos enviados)."""
        if not self.banco:
            return 0
        with self.banco.conn:
            cur = self.banco.conn.execute(
                "DELETE FROM fila_sync WHERE estado IN ('pendente', 'erro')")
        return cur.rowcount

    # ---------------------------------------------------------------- voz / som (Admin)
    def _aplicar_ajustes_som(self, ajustes: Dict):
        loc = self.som.locutor
        if not loc:
            return
        if ajustes.get("volume") is not None:
            loc.set_volume(ajustes["volume"])
        if ajustes.get("velocidade") is not None:
            loc.set_velocidade(ajustes["velocidade"])
        if ajustes.get("voz"):
            loc.definir_voz(ajustes["voz"])

    def _aplicar_config_som(self):
        """Carrega frases/voz/volume/áudios salvos em config.json para o ModuloSom."""
        cfg = self.config.get("som") or {}
        self.som.definir_frases(cfg.get("frases"))
        self.som.definir_audios(self._mapa_audios())
        self.som.definir_habilitados(cfg.get("habilitados"))
        self._aplicar_ajustes_som(cfg)

    def som_info(self) -> Dict:
        loc = self.som.locutor
        base = loc.status() if loc else {
            "tts_ativo": False, "volume": 0.9, "velocidade": 180,
            "voz_id": None, "vozes": [], "edge_disponivel": False}
        return {"ativo": self.som.ativo, "frases": self.som.frases_publicas(),
                "audios": self.som.audios_publicos(),
                "opcoes": self._cfg_som(), **base}

    # ----- vozes neurais offline (Piper) -----
    def vozes_info(self) -> Dict:
        """Catálogo curado + modelos já instalados (sem tocar no TTS)."""
        return {"piper_disponivel": piper_disponivel(),
                "modelos": listar_modelos_neural()}

    def instalar_voz_neural(self, modelo: str) -> Dict:
        """Baixa um modelo e passa a usá-lo; a lista de vozes é recontada."""
        resultado = instalar_modelo_neural(modelo)
        voz_id = PREFIXO_PIPER + resultado["caminho"]
        cfg = carregar_config()
        som_cfg = cfg.get("som") or {}
        som_cfg["voz"] = voz_id
        cfg["som"] = som_cfg
        salvar_config(cfg)
        self.config = cfg
        loc = self.som.locutor
        if loc:
            loc.recarregar_vozes()
            loc.definir_voz(voz_id)
        # publicar() mexe nas filas asyncio: quem chamou (API) publica no loop.
        return resultado

    def remover_voz_neural(self, modelo: str) -> Dict:
        """Remove um modelo e, se era o escolhido, volta para voz do Windows."""
        resultado = remover_modelo_neural(modelo)
        alvo = os.path.normcase(os.path.abspath(
            os.path.join(dir_vozes(), resultado["modelo"] + ".onnx")))
        cfg = carregar_config()
        som_cfg = cfg.get("som") or {}
        atual = str(som_cfg.get("voz") or "")
        if atual.startswith(PREFIXO_PIPER):
            caminho = atual[len(PREFIXO_PIPER):]
            if os.path.normcase(os.path.abspath(caminho)) == alvo:
                som_cfg.pop("voz", None)
                cfg["som"] = som_cfg
                salvar_config(cfg)
                self.config = cfg
                loc = self.som.locutor
                if loc:
                    loc.recarregar_vozes()
                    loc.definir_voz(None)
        return resultado

    # ----- áudios gravados por frase (substituem a locução TTS) -----
    _EXTS_AUDIO = (".wav", ".mp3", ".ogg", ".m4a", ".wma", ".aac", ".flac")

    def _dir_audios(self) -> str:
        d = os.path.join(str(dir_dados()), "audios")
        os.makedirs(d, exist_ok=True)
        return d

    def _mapa_audios(self, cfg: Optional[Dict] = None) -> Dict[str, str]:
        cfg = cfg or self.config
        som_cfg = cfg.get("som") or {}
        d = self._dir_audios()
        mapa: Dict[str, str] = {}
        for chave, arquivo in (som_cfg.get("audios") or {}).items():
            p = os.path.join(d, str(arquivo))
            if os.path.isfile(p):
                mapa[chave] = p
        return mapa

    def _remover_arquivo_audio(self, chave: str):
        d = self._dir_audios()
        for ext in self._EXTS_AUDIO:
            p = os.path.join(d, chave + ext)
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def salvar_audio(self, chave: str, nome: str, dados: bytes) -> Dict:
        from .som import FRASES_TTS
        if chave not in FRASES_TTS:
            raise ValueError("frase desconhecida")
        if not dados:
            raise ValueError("arquivo vazio")
        ext = os.path.splitext(nome or "")[1].lower() or ".wav"
        if ext not in self._EXTS_AUDIO:
            raise ValueError(f"formato não suportado ({ext}) — use WAV ou MP3")
        self._remover_arquivo_audio(chave)
        destino = os.path.join(self._dir_audios(), chave + ext)
        with open(destino, "wb") as fh:
            fh.write(dados)
        cfg = carregar_config()
        som_cfg = cfg.get("som") or {}
        audios = dict(som_cfg.get("audios") or {})
        audios[chave] = os.path.basename(destino)
        som_cfg["audios"] = audios
        cfg["som"] = som_cfg
        salvar_config(cfg)
        self.config = cfg
        self.som.definir_audios(self._mapa_audios(cfg))
        self.publicar("som", {"msg": f"áudio definido para {chave}"})
        return {"ok": True, "chave": chave, "arquivo": os.path.basename(destino)}

    def remover_audio(self, chave: str) -> Dict:
        self._remover_arquivo_audio(chave)
        cfg = carregar_config()
        som_cfg = cfg.get("som") or {}
        audios = dict(som_cfg.get("audios") or {})
        audios.pop(chave, None)
        som_cfg["audios"] = audios
        cfg["som"] = som_cfg
        salvar_config(cfg)
        self.config = cfg
        self.som.definir_audios(self._mapa_audios(cfg))
        self.publicar("som", {"msg": f"áudio removido de {chave}"})
        return {"ok": True}

    def caminho_audio(self, chave: str) -> Optional[str]:
        return self.som.audios.get(chave)

    def ouvir_som(self, texto: Optional[str] = None, chave: Optional[str] = None,
                  **ajustes) -> Dict:
        """Pré-escuta de uma frase (Admin) — não altera a configuração salva."""
        if not texto and chave:
            texto = self.som.texto(chave)
        if not texto or not str(texto).strip():
            raise ValueError("frase vazia — escreva o texto antes de ouvir")
        texto = self.som.com_exemplo(str(texto))
        self._aplicar_ajustes_som(ajustes)
        falou = self.som.ouvir(texto, chave=chave)
        return {"ok": True, "texto": texto, "falado": falou,
                "tts_ativo": bool(self.som.locutor and self.som.locutor.tts_ativo)}

    def salvar_som(self, frases: Optional[Dict] = None, volume=None,
                   velocidade=None, voz=None, intervalo_posicoes=None,
                   posicoes_topo=None, anunciar_volta=None,
                   anunciar_a_cada_voltas=None,
                   anunciar_recorde_pessoal=None,
                   anunciar_recorde_pista=None,
                   anunciar_posicoes_classificacao_durante=None,
                   anunciar_posicoes_classificacao_depois=None,
                   anunciar_posicoes_corrida_durante=None,
                   anunciar_posicoes_corrida_depois=None,
                   som_passagem=None, som_lider=None,
                   som_menor_volta=None, bip_luz=None, bip_vai=None,
                   alarme_fim_corrida=None, falar_tempo_restante=None,
                   tempo_restante_seg=None, tempo_restante_repetir_seg=None,
                   posicoes_troca_lider=None, ler_tempos_treino=None,
                   ler_estimativa_mudanca=None, ler_estimativa_cada_voltas=None,
                   ler_recorde_melhor_volta_baterias=None,
                   ler_todas_voltas_treino_livre=None,
                   ler_classificacao_cada_min=None,
                   ler_classificacao_durante_corrida=None,
                   comecar_leitura_volta_n=None, casas_decimais_volta=None,
                   ignorar_voltas_maiores_que=None, omitir_minutos_ritmo=None,
                   chamar_pilotos_por=None,
                   habilitados: Optional[Dict] = None, **extras) -> Dict:
        # os checkboxes dedicados de bip também ligam/desligam a chave do ModuloSom
        if any(v is not None for v in (som_passagem, som_lider,
                                       som_menor_volta, bip_luz, bip_vai)):
            base = dict(habilitados) if habilitados else dict(self.som.habilitados)
            if som_passagem is not None:
                base["passagem"] = bool(som_passagem)
            if som_lider is not None:
                base["lider"] = bool(som_lider)
            if som_menor_volta is not None:
                base["menor_volta"] = bool(som_menor_volta)
            if bip_luz is not None:
                base["bip_luz"] = bool(bip_luz)
            if bip_vai is not None:
                base["bip_vai"] = bool(bip_vai)
            habilitados = base
        if frases:
            self.som.definir_frases(frases)
        if habilitados is not None:
            self.som.definir_habilitados(habilitados)
        self._aplicar_ajustes_som({"volume": volume, "velocidade": velocidade,
                                   "voz": voz})
        cfg = carregar_config()
        som_cfg = cfg.get("som") or {}
        if frases:
            som_cfg["frases"] = {**(som_cfg.get("frases") or {}), **frases}
        if habilitados is not None:
            som_cfg["habilitados"] = {**(som_cfg.get("habilitados") or {}),
                                      **{k: bool(v) for k, v in habilitados.items()}}
        if volume is not None:
            som_cfg["volume"] = float(volume)
        if velocidade is not None:
            som_cfg["velocidade"] = int(velocidade)
        if voz:
            som_cfg["voz"] = voz
        # anúncios automáticos (posições em intervalo + recordes)
        if intervalo_posicoes is not None:
            som_cfg["intervalo_posicoes"] = max(0.0, float(intervalo_posicoes))
        if posicoes_topo is not None:
            som_cfg["posicoes_topo"] = max(1, int(posicoes_topo))
        if anunciar_volta is not None:
            som_cfg["anunciar_volta"] = bool(anunciar_volta)
        if anunciar_a_cada_voltas is not None:
            som_cfg["anunciar_a_cada_voltas"] = max(0, int(anunciar_a_cada_voltas))
        if anunciar_recorde_pessoal is not None:
            som_cfg["anunciar_recorde_pessoal"] = bool(anunciar_recorde_pessoal)
        if anunciar_recorde_pista is not None:
            som_cfg["anunciar_recorde_pista"] = bool(anunciar_recorde_pista)
        # anúncio de posições por tipo de sessão (durante/depois)
        if anunciar_posicoes_classificacao_durante is not None:
            som_cfg["anunciar_posicoes_classificacao_durante"] = \
                bool(anunciar_posicoes_classificacao_durante)
        if anunciar_posicoes_classificacao_depois is not None:
            som_cfg["anunciar_posicoes_classificacao_depois"] = \
                bool(anunciar_posicoes_classificacao_depois)
        if anunciar_posicoes_corrida_durante is not None:
            som_cfg["anunciar_posicoes_corrida_durante"] = \
                bool(anunciar_posicoes_corrida_durante)
        if anunciar_posicoes_corrida_depois is not None:
            som_cfg["anunciar_posicoes_corrida_depois"] = \
                bool(anunciar_posicoes_corrida_depois)
        if som_passagem is not None:
            som_cfg["som_passagem"] = bool(som_passagem)
        if som_lider is not None:
            som_cfg["som_lider"] = bool(som_lider)
        if som_menor_volta is not None:
            som_cfg["som_menor_volta"] = bool(som_menor_volta)
        if bip_luz is not None:
            som_cfg["bip_luz"] = bool(bip_luz)
        if bip_vai is not None:
            som_cfg["bip_vai"] = bool(bip_vai)
        # anúncios estendidos (C39/C42) — a interface envia todas as opções
        if alarme_fim_corrida is not None:
            som_cfg["alarme_fim_corrida"] = bool(alarme_fim_corrida)
        if falar_tempo_restante is not None:
            som_cfg["falar_tempo_restante"] = bool(falar_tempo_restante)
        if tempo_restante_seg is not None:
            som_cfg["tempo_restante_seg"] = max(0, int(tempo_restante_seg))
        if tempo_restante_repetir_seg is not None:
            som_cfg["tempo_restante_repetir_seg"] = \
                max(0, int(tempo_restante_repetir_seg))
        if posicoes_troca_lider is not None:
            som_cfg["posicoes_troca_lider"] = max(0, int(posicoes_troca_lider))
        if ler_tempos_treino is not None:
            som_cfg["ler_tempos_treino"] = bool(ler_tempos_treino)
        if ler_estimativa_mudanca is not None:
            som_cfg["ler_estimativa_mudanca"] = bool(ler_estimativa_mudanca)
        if ler_estimativa_cada_voltas is not None:
            som_cfg["ler_estimativa_cada_voltas"] = \
                max(0, int(ler_estimativa_cada_voltas))
        if ler_recorde_melhor_volta_baterias is not None:
            som_cfg["ler_recorde_melhor_volta_baterias"] = \
                bool(ler_recorde_melhor_volta_baterias)
        if ler_todas_voltas_treino_livre is not None:
            som_cfg["ler_todas_voltas_treino_livre"] = \
                bool(ler_todas_voltas_treino_livre)
        if ler_classificacao_cada_min is not None:
            som_cfg["ler_classificacao_cada_min"] = \
                max(0, int(ler_classificacao_cada_min))
        if ler_classificacao_durante_corrida is not None:
            som_cfg["ler_classificacao_durante_corrida"] = \
                bool(ler_classificacao_durante_corrida)
        if comecar_leitura_volta_n is not None:
            som_cfg["comecar_leitura_volta_n"] = max(1, int(comecar_leitura_volta_n))
        if casas_decimais_volta is not None:
            som_cfg["casas_decimais_volta"] = min(3, max(0, int(casas_decimais_volta)))
        if ignorar_voltas_maiores_que is not None:
            som_cfg["ignorar_voltas_maiores_que"] = \
                max(0, int(ignorar_voltas_maiores_que))
        if omitir_minutos_ritmo is not None:
            som_cfg["omitir_minutos_ritmo"] = bool(omitir_minutos_ritmo)
        if chamar_pilotos_por is not None and str(chamar_pilotos_por) in (
                "nome", "numero", "dorsal"):
            som_cfg["chamar_pilotos_por"] = str(chamar_pilotos_por)
        cfg["som"] = som_cfg
        salvar_config(cfg)
        self.config = cfg
        self.publicar("som", {"msg": "preferências de voz/som salvas"})
        return {"ok": True, "salvo": True}

    # ---------------------------------------------------------------- pilotos (Admin)
    #: funções extra opcionais que um piloto pode acumular
    FUNCOES_PILOTO = ("superuser", "admin", "gestor")

    @staticmethod
    def _parse_transponders(valor) -> List[int]:
        if valor is None or valor == "":
            return []
        brutos = valor if isinstance(valor, (list, tuple)) else \
            str(valor).replace(";", ",").split(",")
        codigos = []
        for b in brutos:
            b = str(b).strip()
            if not b:
                continue
            try:
                codigos.append(int(b))
            except ValueError:
                raise ValueError(f"transponder inválido: {b}")
        return list(dict.fromkeys(codigos))    # remove repetidos mantendo a ordem

    @staticmethod
    def _normaliza_telefone(valor) -> str:
        """Telefone vira a chave natural: guarda só os dígitos."""
        if valor is None:
            return ""
        return "".join(c for c in str(valor) if c.isdigit())

    @classmethod
    def _parse_funcoes(cls, valor) -> str:
        """Normaliza a lista de funções extra (admite CSV, lista ou vazio)."""
        if valor is None or valor == "":
            return ""
        brutos = valor if isinstance(valor, (list, tuple)) else \
            str(valor).replace(";", ",").split(",")
        funcs = []
        for f in brutos:
            f = str(f).strip().lower()
            if not f:
                continue
            if f not in cls.FUNCOES_PILOTO:
                raise ValueError(f"função inválida: {f}")
            if f not in funcs:
                funcs.append(f)
        return ",".join(funcs)

    def listar_pilotos(self) -> List[Dict]:
        saida = []
        for p in self.banco.pilotos_detalhado():
            trad = [int(x) for x in (p["transponders"] or "").split(",") if x.strip()]
            funcoes = [f for f in (p["funcoes"] or "").split(",") if f]
            saida.append({"id": p["id"], "nome": p["nome"], "apelido": p["apelido"],
                          "fonia": p["fonia"] or "", "ativo": bool(p["ativo"]),
                          "telefone": p["telefone"] or "", "funcoes": funcoes,
                          "numero": p["numero"] if p["numero"] else None,
                          "transponders": sorted(trad)})
        return saida

    def _validar_telefone(self, telefone: str, ignorar_id: Optional[int] = None) -> str:
        telefone = self._normaliza_telefone(telefone)
        if not telefone:
            return ""
        if self.banco.piloto_com_telefone(telefone, ignorar_id):
            raise ValueError("telefone já cadastrado para outro piloto")
        return telefone

    def _numero_por_atalho(self, piloto_id: Optional[int]) -> Optional[int]:
        """Número F (1..12) associado ao piloto via atalhos de tecla, se houver."""
        if piloto_id is None:
            return None
        try:
            for k, v in (self.atalhos_teclas or {}).items():
                if int(v) == int(piloto_id):
                    n = int(k)
                    if 1 <= n <= 12:
                        return n
        except Exception:
            pass
        return None

    def _sincronizar_numero_atalho(self, piloto_id: int) -> None:
        """Se o piloto tem atalho F<n>, garante que o número dele seja n."""
        n = self._numero_por_atalho(piloto_id)
        if n is None:
            return
        try:
            p = self.banco.buscar_piloto(piloto_id)
            if p:
                self.banco.atualizar_piloto(
                    piloto_id, p.nome, p.apelido or "",
                    p.fonia or "", bool(p.ativo),
                    p.telefone or "", p.funcoes or "", n)
        except Exception:
            pass

    def _proximo_numero_piloto(self, ignorar_id: Optional[int] = None) -> int:
        """Próximo número livre para piloto (menor inteiro positivo não usado)."""
        try:
            usados = set()
            for p in self.banco.pilotos_detalhado():
                if ignorar_id is not None and p["id"] == ignorar_id:
                    continue
                n = p["numero"]
                if n:
                    usados.add(int(n))
            n = 1
            while n in usados:
                n += 1
            return n
        except Exception:
            return 1

    def criar_piloto(self, nome: str, apelido: str = "", fonia: str = "",
                     transponders=None, telefone: str = "", funcoes=None,
                     numero: Optional[int] = None) -> Dict:
        nome = (nome or "").strip()
        if not nome:
            raise ValueError("informe o nome do piloto")
        tel = self._validar_telefone(telefone)
        funcs = self._parse_funcoes(funcoes)
        if not numero:
            numero = self._proximo_numero_piloto()
        pid = self.banco.criar_piloto(nome, (apelido or "").strip(),
                                      (fonia or "").strip(), tel, funcs, numero)
        self._sincronizar_numero_atalho(pid)
        codigos = self._parse_transponders(transponders)
        if codigos:
            self.banco.definir_transponders(pid, codigos)
        self.publicar("pilotos", {"msg": f"piloto cadastrado: {nome}"})
        return {"id": pid, "nome": nome, "telefone": tel,
                "funcoes": funcs.split(",") if funcs else [], "transponders": codigos,
                "numero": numero}

    def editar_piloto(self, piloto_id: int, nome: str, apelido: str = "",
                      fonia: str = "", ativo: bool = True, transponders=None,
                      telefone: str = "", funcoes=None,
                      numero: Optional[int] = None) -> Dict:
        if not self.banco.buscar_piloto(piloto_id):
            raise ValueError("piloto não encontrado")
        nome = (nome or "").strip()
        if not nome:
            raise ValueError("informe o nome do piloto")
        tel = self._validar_telefone(telefone, ignorar_id=piloto_id)
        funcs = self._parse_funcoes(funcoes)
        if not numero:
            numero = self._numero_por_atalho(piloto_id)
        if not numero:
            p = self.banco.buscar_piloto(piloto_id)
            numero = (p.numero if p and p.numero else None)
        if not numero:
            numero = self._proximo_numero_piloto(ignorar_id=piloto_id)
        self.banco.atualizar_piloto(piloto_id, nome, (apelido or "").strip(),
                                    (fonia or "").strip(), bool(ativo), tel, funcs, numero)
        self._sincronizar_numero_atalho(piloto_id)
        if transponders is not None:
            self.banco.definir_transponders(piloto_id, self._parse_transponders(transponders))
        self.publicar("pilotos", {"msg": f"piloto atualizado: {nome}"})
        return {"id": piloto_id, "nome": nome, "telefone": tel,
                "funcoes": funcs.split(",") if funcs else [], "numero": numero}

    def excluir_piloto(self, piloto_id: int, total: bool = False) -> Dict:
        resultado = self.banco.excluir_piloto(piloto_id, total=total)
        # remove atalhos F1..F12 que apontavam para este piloto
        try:
            restantes = {k: v for k, v in (self.atalhos_teclas or {}).items()
                         if int(v) != int(piloto_id)}
            if restantes != (self.atalhos_teclas or {}):
                self.definir_atalhos_teclas(restantes)
        except Exception:
            pass
        self.publicar("pilotos", {"msg": f"piloto {piloto_id}: {resultado['msg']}"})
        return resultado

    # ---------------------------------------------------------------- busca global
    def buscar(self, termo: str, limite: int = 8) -> Dict:
        """Busca unificada: pilotos, sessões, campeonatos, baterias."""
        termo = (termo or "").strip()
        if not termo:
            return {"termo": termo, "pilotos": [], "sessoes": [],
                    "campeonatos": [], "baterias": []}
        alvo = termo.lower()

        def casa(*vals) -> bool:
            return any(alvo in str(v or "").lower() for v in vals)

        pilotos = []
        for p in self.listar_pilotos():
            tr = " ".join(str(t) for t in p.get("transponders", []))
            if casa(p.get("nome"), p.get("apelido"), p.get("fonia"),
                    p.get("telefone"), tr):
                pilotos.append(p)
                if len(pilotos) >= limite:
                    break

        sessoes = []
        for s in self.banco.listar_sessoes():
            inicio = (s["inicio"] or "")
            if casa(s["tipo"], s["estado"], inicio[:16].replace("T", " ")):
                sessoes.append({
                    "id": s["id"], "tipo": s["tipo"], "estado": s["estado"],
                    "inicio": s["inicio"], "voltas": s["n_voltas"],
                    "pilotos": s["n_pilotos"], "melhor": formatar(s["melhor_us"]),
                    "rotulo": f"{(s['tipo'] or '').capitalize()} "
                              f"{inicio[:16].replace('T', ' ')}".strip(),
                })
                if len(sessoes) >= limite:
                    break

        campeonatos = []
        for c in self.banco.listar_campeonatos():
            if casa(c["nome"]):
                campeonatos.append({"id": c["id"], "nome": c["nome"],
                                    "provas": c["numero_provas"]})
                if len(campeonatos) >= limite:
                    break

        baterias = [{"bateria_id": b["bateria_id"], "nome": b["bateria"],
                     "fase": b["fase"], "etapa": b["etapa"],
                     "campeonato_id": b["campeonato_id"],
                     "campeonato": b["campeonato"]}
                    for b in self.banco.buscar_baterias(termo, limite)]

        return {"termo": termo, "pilotos": pilotos, "sessoes": sessoes,
                "campeonatos": campeonatos, "baterias": baterias}

    # ---------------------------------------------------------------- relatórios
    def relatorio_resumo(self) -> Dict:
        return self.banco.relatorio_contagens()

    def relatorio_pilotos(self) -> List[Dict]:
        saida = []
        for p in self.banco.relatorio_pilotos():
            saida.append({
                "id": p["id"], "nome": p["nome"], "apelido": p["apelido"] or "",
                "telefone": p["telefone"] or "", "ativo": bool(p["ativo"]),
                "funcoes": [f for f in (p["funcoes"] or "").split(",") if f],
                "voltas": int(p["voltas"] or 0), "sessoes": int(p["sessoes"] or 0),
                "melhor": formatar(p["melhor_us"]), "melhor_us": p["melhor_us"],
                "ultima_sessao": p["ultima_sessao"],
            })
        return saida

    def relatorio_sessoes(self, tipo: Optional[str] = None,
                          de: Optional[str] = None, ate: Optional[str] = None) -> List[Dict]:
        saida = []
        for s in self.banco.listar_sessoes():
            if s["simulacao"]:
                continue   # simulação não alimenta relatório/CSV (extração de dados)
            inicio = s["inicio"] or ""
            if tipo and s["tipo"] != tipo:
                continue
            if de and inicio[:10] < de:
                continue
            if ate and inicio[:10] > ate:
                continue
            saida.append({
                "id": s["id"], "tipo": s["tipo"], "estado": s["estado"],
                "inicio": inicio, "fim": s["fim"],
                "voltas": int(s["n_voltas"] or 0), "pilotos": int(s["n_pilotos"] or 0),
                "melhor": formatar(s["melhor_us"]), "melhor_us": s["melhor_us"],
                "rotulo": f"{(s['tipo'] or '').capitalize()} " +
                          (s["inicio"] or "")[:16].replace("T", " "),
            })
        return saida

    def relatorio_sessao(self, sessao_id: str) -> Dict:
        return self.historico_sessao(sessao_id)

    def relatorio_csv(self, tipo: str, termo: str = "") -> str:
        """Gera CSV (;) de um relatório para download."""
        import csv
        import io
        buffer = io.StringIO()
        w = csv.writer(buffer, delimiter=";", lineterminator="\n")
        if tipo == "pilotos":
            w.writerow(["ID", "Nome", "Apelido", "Telefone", "Funções", "Ativo",
                        "Voltas", "Sessões", "Melhor volta"])
            for p in self.relatorio_pilotos():
                w.writerow([p["id"], p["nome"], p["apelido"], p["telefone"],
                            " ".join(p["funcoes"]), "sim" if p["ativo"] else "não",
                            p["voltas"], p["sessoes"], p["melhor"]])
        else:
            w.writerow(["ID", "Tipo", "Estado", "Início", "Fim", "Pilotos",
                        "Voltas", "Melhor volta"])
            for s in self.relatorio_sessoes():
                w.writerow([s["id"], s["tipo"], s["estado"], s["inicio"], s["fim"],
                            s["pilotos"], s["voltas"], s["melhor"]])
        return buffer.getvalue()

    # ---------------------------------------------------------------- notificações (Admin)
    PADRAO_NOTIFICACOES = {
        "decoder_offline": True, "ghost_lap": True, "fila_upload": True,
        "recorde": True, "navegador": False, "som_alerta": True,
    }

    def notificacoes(self) -> Dict:
        base = dict(self.PADRAO_NOTIFICACOES)
        base.update({k: v for k, v in (self.config.get("notificacoes") or {}).items()
                     if k in base})
        return base

    def salvar_notificacoes(self, valores: Dict) -> Dict:
        atuais = self.notificacoes()
        for k, v in (valores or {}).items():
            if k in atuais:
                atuais[k] = bool(v)
        cfg = carregar_config()
        cfg["notificacoes"] = atuais
        salvar_config(cfg)
        self.config = cfg
        self.publicar("notificacoes", {"msg": "preferências de notificação salvas"})
        return {"ok": True, "notificacoes": atuais}

    # ---------------------------------------------------------------- banner do dashboard (carrossel)
    #: slides padrão do carrossel. "aviso" é editável; "decoder" e "campeonato"
    #: são painéis ao vivo montados pelo front-end.
    PADRAO_BANNER = [
        {"tipo": "aviso", "tag": "PRÓXIMA SESSÃO", "titulo": "Treino Livre",
         "sub": "hoje 14:00",
         "texto": "Krathus Arena · 29 pilotos inscritos · regulamento e grid do "
                  "campeonato definidos no CTAD (fonte única).",
         "botao": "Abrir painel do operador", "acao": "operador"},
        {"tipo": "decoder"},
        {"tipo": "campeonato"},
    ]

    def banner(self) -> Dict:
        """Slides do carrossel do dashboard (configuráveis no Admin).

        O texto de um slide ``aviso`` pode conter ``{pilotos}``, que é
        substituído pelo nº de inscritos do campeonato mais recente.
        """
        slides = self.config.get("banner") or self.PADRAO_BANNER
        n_pilotos = None
        try:
            camps = self.banco.listar_campeonatos() if self.banco else []
            if camps:
                n_pilotos = len(self.banco.listar_inscricoes(camps[0]["id"]))
        except Exception:
            n_pilotos = None
        saida = []
        for s in slides:
            s = dict(s)
            if s.get("tipo") == "aviso" and "{pilotos}" in (s.get("texto") or ""):
                s["texto"] = s["texto"].replace(
                    "{pilotos}", str(n_pilotos) if n_pilotos is not None else "—")
            saida.append(s)
        return {"slides": saida}

    def salvar_banner(self, slides) -> Dict:
        """Grava os slides do carrossel (Admin → Carrossel)."""
        if not isinstance(slides, list) or not slides:
            raise ValueError("banner inválido — informe ao menos um slide")
        limpo = []
        for s in slides:
            tipo = str(s.get("tipo") or "aviso")
            if tipo == "aviso":
                limpo.append({
                    "tipo": "aviso",
                    "tag": str(s.get("tag") or ""),
                    "titulo": str(s.get("titulo") or ""),
                    "sub": str(s.get("sub") or ""),
                    "texto": str(s.get("texto") or ""),
                    "botao": str(s.get("botao") or ""),
                    "acao": str(s.get("acao") or "operador"),
                })
            elif tipo in ("decoder", "campeonato"):
                limpo.append({"tipo": tipo})
            else:
                raise ValueError(f"tipo de slide desconhecido: {tipo}")
        cfg = carregar_config()
        cfg["banner"] = limpo
        salvar_config(cfg)
        self.config = cfg
        self.publicar("sistema", {"msg": "banner do dashboard atualizado"})
        return {"ok": True, "slides": limpo}

    # ---------------------------------------------------------------- campeonato (plano de etapas)
    #: sequência padrão do tipo de sessão "Campeonato"
    PADRAO_CAMPEONATO = [
        {"etapa": "treino", "rotulo": "Treino", "duracao": 10},
        {"etapa": "intervalo", "rotulo": "Intervalo", "duracao": 5},
        {"etapa": "classificacao", "rotulo": "Classificação", "duracao": 10},
        {"etapa": "intervalo", "rotulo": "Intervalo", "duracao": 5},
        {"etapa": "corrida", "rotulo": "Corrida", "duracao": 20},
    ]

    def campeonato_plano(self) -> Dict:
        """Plano do campeonato (etapas) e a duração total exata."""
        cfg = self.config.get("campeonato_plano") or {}
        etapas = cfg.get("etapas") or self.PADRAO_CAMPEONATO
        etapas = [{"etapa": e.get("etapa") or "etapa",
                   "rotulo": e.get("rotulo") or e.get("etapa") or "Etapa",
                   "duracao": max(0, int(e.get("duracao") or 0))} for e in etapas]
        total = sum(e["duracao"] for e in etapas)
        if total >= 60:
            exata = f"{total // 60}h{total % 60:02d}min"
        else:
            exata = f"{total} min"
        try:
            n_provas = max(1, int(cfg.get("numero_provas") or 1))
        except (TypeError, ValueError):
            n_provas = 1
        return {"etapas": etapas, "total_min": total, "duracao_exata": exata,
                "numero_provas": n_provas,
                "treino_min": cfg.get("treino_min", 10),
                "classificacao_min": cfg.get("classificacao_min", 10),
                "corrida_min": cfg.get("corrida_min", 20),
                "intervalo_min": cfg.get("intervalo_min", 5),
                "class_3voltas": bool(cfg.get("class_3voltas", True))}

    @staticmethod
    def _etapas_para_provas(n_provas: int, d_treino: int = 10,
                            d_class: int = 10, d_corr: int = 20,
                            d_int: int = 5) -> list:
        """Um treino + uma classificação na abertura, depois uma corrida por etapa."""
        etapas = [
            {"etapa": "treino", "rotulo": "Treino", "duracao": d_treino},
            {"etapa": "intervalo", "rotulo": "Intervalo", "duracao": d_int},
            {"etapa": "classificacao", "rotulo": "Classificação", "duracao": d_class},
        ]
        for p in range(1, n_provas + 1):
            suf = f" P{p}" if n_provas > 1 else ""
            etapas += [
                {"etapa": "intervalo", "rotulo": "Intervalo", "duracao": d_int},
                {"etapa": "corrida", "rotulo": f"Corrida{suf}", "duracao": d_corr},
            ]
        return etapas

    def _migrar_plano_campeonato(self) -> None:
        """Converte o plano salvo no formato antigo (uma classificação por prova)
        para o novo: um treino + uma classificação, depois uma corrida por etapa.

        A sequência na UI é somente-leitura, então regenerá-la preserva as
        durações e o nº de provas escolhidos pelo usuário.
        """
        cfg = self.config.get("campeonato_plano") or {}
        etapas = cfg.get("etapas") or []
        classifs = [e for e in etapas if (e or {}).get("etapa") == "classificacao"]
        if len(classifs) <= 1:
            return  # já está no formato novo (ou o plano está vazio)
        n = max(1, int(cfg.get("numero_provas") or 1))
        novo = self._etapas_para_provas(
            n, int(cfg.get("treino_min", 10)), int(cfg.get("classificacao_min", 10)),
            int(cfg.get("corrida_min", 20)), int(cfg.get("intervalo_min", 5)))
        geral = carregar_config()
        geral.setdefault("campeonato_plano", {})["etapas"] = novo
        salvar_config(geral)
        self.config = geral
        log.info("plano do campeonato migrado para o formato novo (%d corrida(s))", n)

    def montar_plano_campeonato(self, numero_provas: int = 1, treino=None,
                                classificacao=None, corrida=None,
                                intervalo=None, class_3voltas=None) -> Dict:
        """Remonta a sequência: durações escolhidas 1 vez + nº de provas."""
        try:
            n_provas = max(1, min(int(numero_provas), 20))
        except (TypeError, ValueError):
            raise ValueError("nº de provas inválido (1–20)")
        cfg = carregar_config()
        anterior = cfg.get("campeonato_plano") or {}

        def _dur(valor, chave, padrao):
            for candidato in (valor, anterior.get(chave)):
                try:
                    return max(0, int(candidato))
                except (TypeError, ValueError):
                    continue
            return padrao

        d_treino = _dur(treino, "treino_min", 10)
        d_class = _dur(classificacao, "classificacao_min", 10)
        d_corr = _dur(corrida, "corrida_min", 20)
        d_int = _dur(intervalo, "intervalo_min", 5)
        cfg["campeonato_plano"] = {
            "etapas": self._etapas_para_provas(n_provas, d_treino, d_class,
                                               d_corr, d_int),
            "numero_provas": n_provas, "treino_min": d_treino,
            "classificacao_min": d_class, "corrida_min": d_corr,
            "intervalo_min": d_int,
            "class_3voltas": (bool(class_3voltas) if class_3voltas is not None
                              else bool(anterior.get("class_3voltas", True)))}
        salvar_config(cfg)
        self.config = cfg
        self.publicar("campeonato", {"msg": f"sequência remontada: {n_provas} prova(s)"})
        return {"ok": True, **self.campeonato_plano()}

    def salvar_campeonato_plano(self, etapas) -> Dict:
        if not isinstance(etapas, list) or not etapas:
            raise ValueError("plano do campeonato inválido")
        limpo = [{"etapa": str(e.get("etapa") or "etapa"),
                  "rotulo": str(e.get("rotulo") or e.get("etapa") or "Etapa"),
                  "duracao": max(0, int(e.get("duracao") or 0))} for e in etapas]
        cfg = carregar_config()
        anterior = cfg.get("campeonato_plano") or {}
        for chave in ("numero_provas", "treino_min", "classificacao_min",
                      "corrida_min", "intervalo_min", "class_3voltas"):
            if chave in anterior:
                cfg["campeonato_plano"][chave] = anterior[chave]
        cfg["campeonato_plano"]["etapas"] = limpo
        salvar_config(cfg)
        self.config = cfg
        self.publicar("campeonato", {"msg": "plano do campeonato salvo"})
        return {"ok": True, **self.campeonato_plano()}

    def definir_class_regra(self, class_3voltas: bool) -> Dict:
        """Define como a classificação monta o grid das corridas.

        * ``True``  -> média das 3 melhores voltas **consecutivas** (padrão);
        * ``False`` -> melhor volta única.
        """
        cfg = carregar_config()
        cfg.setdefault("campeonato_plano", {})["class_3voltas"] = bool(class_3voltas)
        salvar_config(cfg)
        self.config = cfg
        regra = "3 melhores voltas (média)" if class_3voltas else "melhor volta"
        self.publicar("campeonato", {"msg": f"classificação: grid pela {regra}"})
        return {"ok": True, **self.campeonato_plano()}

    def iniciar_campeonato(self, tempo_minimo_s: float = 0,
                           campeonato_id: Optional[int] = None) -> Dict:
        """Inicia a sequência do campeonato pela primeira etapa (Treino)."""
        plano = self.campeonato_plano()
        etapas = plano["etapas"]
        indice = next((i for i, e in enumerate(etapas) if e["etapa"] != "intervalo"), 0)
        primeira = etapas[indice]
        tipo = primeira["etapa"] if primeira["etapa"] in ("treino", "classificacao", "corrida") \
            else "corrida"
        if not self.iniciar_sessao(tipo, tempo_minimo_s=tempo_minimo_s,
                                   duracao=primeira["duracao"], criterio="tempo"):
            raise ValueError("já existe uma sessão em andamento")
        nome_camp = None
        if campeonato_id is not None:
            try:
                nome_camp = (self.banco.campeonato(campeonato_id) or {}).get("nome")
            except Exception:
                nome_camp = None
        self.campeonato_ativo = {"plano": plano, "indice": indice,
                                 "tempo_minimo_s": tempo_minimo_s,
                                 "campeonato_id": campeonato_id,
                                 "campeonato_nome": nome_camp}
        self.publicar("campeonato", {"msg": f"campeonato iniciado — {primeira['rotulo']}",
                                     "estado": self.campeonato_estado()})
        return {"ok": True, "etapa": primeira, "plano": plano, **self.campeonato_estado()}

    def campeonato_estado(self) -> Dict:
        """Situação do campeonato em andamento (etapa atual e próxima)."""
        if not self.campeonato_ativo:
            return {"ativo": False, "plano": self.campeonato_plano()}
        ativo = self.campeonato_ativo
        etapas = ativo["plano"]["etapas"]
        i = ativo["indice"]
        return {"ativo": True, "indice": i, "etapa": etapas[i],
                "numero": i + 1, "total": len(etapas),
                "campeonato_id": ativo.get("campeonato_id"),
                "campeonato_nome": ativo.get("campeonato_nome"),
                "proxima": etapas[i + 1] if i + 1 < len(etapas) else None,
                "plano": ativo["plano"]}

    def campeonato_proxima(self) -> Dict:
        """Avança para a próxima etapa — avanço MANUAL, disparado pelo operador."""
        if not self.campeonato_ativo:
            raise ValueError("nenhum campeonato em andamento")
        ativo = self.campeonato_ativo
        etapas = ativo["plano"]["etapas"]
        prox_i = ativo["indice"] + 1
        if prox_i >= len(etapas):
            if self.motor and self.motor.estado.value not in ("parado", "finalizado"):
                self.finalizar()
            self.campeonato_ativo = None
            self.publicar("campeonato", {"msg": "campeonato concluído",
                                         "estado": self.campeonato_estado()})
            return {"ok": True, "concluido": True, **self.campeonato_estado()}
        etapa = etapas[prox_i]
        # encerra a etapa atual antes de mudar (intervalo não tem sessão própria)
        if self.motor and self.motor.estado.value not in ("parado", "finalizado"):
            self.finalizar()
        self._cancelar_regressiva()
        if etapa["etapa"] in ("treino", "classificacao", "corrida"):
            self.iniciar_sessao(etapa["etapa"],
                                tempo_minimo_s=ativo.get("tempo_minimo_s", 0),
                                duracao=etapa["duracao"], criterio="tempo")
        elif etapa["etapa"] == "intervalo":
            # intervalo: zera o relógio e conta a regressiva configurada
            self.inicio_sessao_us = agora_monotonic_us()
            self._tempo_final_s = None
            self._pausa_inicio_us = None
            self._pausado_total_us = 0
            self.pausado = False
            self._regressiva = {"dur_s": max(0, int(etapa.get("duracao") or 0)) * 60,
                                "rotulo": etapa.get("rotulo") or "Intervalo",
                                "indice": prox_i}
            proxima = etapas[prox_i + 1] if prox_i + 1 < len(etapas) else None
            try:
                asyncio.get_running_loop()
                self._task_regressiva = asyncio.create_task(
                    self._loop_regressiva(prox_i, (proxima or {}).get("rotulo", "")))
            except RuntimeError:
                pass
        ativo["indice"] = prox_i
        self.publicar("campeonato", {"msg": f"etapa {etapa['rotulo']}",
                                     "estado": self.campeonato_estado()})
        return {"ok": True, **self.campeonato_estado()}

    def campeonato_encerrar(self) -> Dict:
        """Encerra o campeonato em andamento."""
        if self.motor and self.motor.estado.value not in ("parado", "finalizado"):
            self.finalizar()
        self.campeonato_ativo = None
        self._cancelar_regressiva()
        self.publicar("campeonato", {"msg": "campeonato encerrado pelo operador",
                                     "estado": self.campeonato_estado()})
        return {"ok": True, "ativo": False}

    # ---------------------------------------------------------------- campeonatos (Fase 5)
    def _regulamento(self, camp) -> "Regulamento":
        return Regulamento(
            tabela=json.loads(camp["pontuacao_tabela"]),
            drop_rounds=int(camp["drop_rounds"]),
            bonus_pole=int(camp["bonus_pole"]),
            bonus_melhor_volta=int(camp["bonus_melhor_volta"]),
            numero_provas=int(camp["numero_provas"]),
            pilotos_por_prova=int(camp["pilotos_por_prova"]),
            pilotos_por_chave=int(self._max_por_chave(camp)))

    @staticmethod
    def _max_por_chave(camp) -> int:
        """Teto de pilotos por chave — com fallback para ``pilotos_por_prova`` (CTAD)."""
        try:
            valor = camp["pilotos_por_chave"]
        except (IndexError, KeyError):
            valor = None
        return int(valor or camp["pilotos_por_prova"] or PADRAO_PILOTOS_POR_CHAVE)

    def criar_campeonato(self, nome: str, numero_provas: int = 4,
                         pilotos_por_prova: int = 10, drop_rounds: int = 0,
                         bonus_pole: int = 0, bonus_melhor_volta: int = 0,
                         tabela=None, pilotos_por_chave: int = 10,
                         inverter_bateria: int = 0) -> int:
        if not nome or not nome.strip():
            raise ValueError("nome do campeonato é obrigatório")
        cid = self.banco.criar_campeonato(
            nome.strip(), numero_provas, pilotos_por_prova, tabela,
            drop_rounds, bonus_pole, bonus_melhor_volta,
            pilotos_por_chave=pilotos_por_chave,
            inverter_bateria=inverter_bateria)
        self.publicar("campeonato", {"msg": f"campeonato '{nome.strip()}' criado"})
        return cid

    def campeonatos_resumo(self) -> List[Dict]:
        return [{"id": c["id"], "nome": c["nome"],
                 "numero_provas": c["numero_provas"],
                 "pilotos_por_prova": c["pilotos_por_prova"],
                 "pilotos_por_chave": self._max_por_chave(c),
                 "inverter_bateria": bool(c["inverter_bateria"]),
                 "drop_rounds": c["drop_rounds"],
                 "inscritos": len(self.banco.listar_inscricoes(c["id"]))}
                for c in self.banco.listar_campeonatos()]

    # ---------------------------------------------------------------- sistema de chaves
    def campeonato_definir_chaves(self, campeonato_id: int, max_por_chave=None,
                                  inverter_bateria=None) -> Dict:
        """Ajusta o teto de pilotos por chave e a inversão da bateria seguinte."""
        camp = self.banco.campeonato(campeonato_id)
        if not camp:
            raise ValueError("campeonato não encontrado")
        self.banco.definir_chaves(campeonato_id, max_por_chave, inverter_bateria)
        self.publicar("campeonato", {"msg": "sistema de chaves atualizado"})
        return self.campeonato_grids(campeonato_id)

    def campeonato_grids(self, campeonato_id: int) -> Dict:
        """Grades por prova, cada uma dividida em Chave A/B/C… (diretiva do CTAD)."""
        camp = self.banco.campeonato(campeonato_id)
        if not camp:
            raise ValueError("campeonato não encontrado")
        insc = self.banco.listar_inscricoes(campeonato_id)
        inscritos = [PilotoCamp(piloto_id=r["piloto_id"], nome=r["nome"],
                                transponder=r["transponder"],
                                frequencia=r["frequencia"],
                                pontos_ranking=r["pontos_ranking"] or 0)
                     for r in insc]
        maxc = self._max_por_chave(camp)
        inverter = bool(camp["inverter_bateria"])

        # prova 1: ordem da classificação (última sessão de classificação finalizada)
        class_voltas = None
        sess = self.banco.ultima_sessao("classificacao")
        if sess:
            ids = {p.piloto_id for p in inscritos}
            vpp = {pid: v for pid, v in self.banco.voltas_por_piloto(sess["id"]).items()
                   if pid in ids}
            if vpp:
                class_voltas = vpp

        # regra do grid: média das 3 melhores voltas consecutivas (padrão) ou melhor volta
        n_melhores = 3 if self.campeonato_plano().get("class_3voltas", True) else 1

        # provas seguintes: classificação das etapas já lançadas (posição importada)
        resultados_por_prova = []
        for etapa in self.banco.listar_etapas(campeonato_id):
            linhas = self.banco.classificacao_etapa(etapa["id"])
            if linhas:
                resultados_por_prova.append([
                    {"piloto_id": l["piloto_id"], "posicao": l["posicao"],
                     "melhor_volta_s": (l["melhor_volta_us"] / 1_000_000
                                        if l["melhor_volta_us"] else None)}
                    for l in linhas])

        grids = montar_grids_campeonato(
            inscritos, self._max_por_chave(camp),
            resultados_por_prova=resultados_por_prova or None,
            class_voltas=class_voltas, inverter_seguinte=inverter,
            n_provas=int(camp["numero_provas"] or 1), n_melhores=n_melhores)

        return {"ok": True, "campeonato_id": campeonato_id, "nome": camp["nome"],
                "max_por_chave": self._max_por_chave(camp),
                "inverter_bateria": inverter, "inscritos": len(inscritos),
                "grids": [{
                    "prova": g["prova"], "criterio": g["criterio"],
                    "max_por_chave": g["max_por_chave"],
                    "distribuicao": g["distribuicao"],
                    "chaves": [{"nome": c.nome,
                                "pilotos": [{"piloto_id": p.piloto_id, "nome": p.nome}
                                            for p in c.pilotos]}
                               for c in g["chaves"]],
                } for g in grids]}

    def campeonato_detalhe(self, campeonato_id: int) -> Dict:
        camp = self.banco.campeonato(campeonato_id)
        if not camp:
            raise ValueError("campeonato não encontrado")
        inscricoes = [{"piloto_id": i["piloto_id"], "nome": i["nome"],
                       "transponder": i["transponder"], "frequencia": i["frequencia"],
                       "pontos_ranking": i["pontos_ranking"]}
                      for i in self.banco.listar_inscricoes(campeonato_id)]
        baterias = []
        for b in self.banco.listar_baterias(campeonato_id):
            resultados = self.banco.resultados_bateria(b["id"])
            pilotos_bat = [PilotoCamp(piloto_id=i["piloto_id"], nome=i["nome"],
                                      transponder=i["transponder"],
                                      frequencia=i["frequencia"])
                           for i in inscricoes]  # validação por inscritos do campeonato
            # conflito só entre pilotos desta bateria (resultados conhecidos)
            nomes_bat = {r["nome"] for r in resultados}
            pilotos_bat = [p for p in pilotos_bat if p.nome in nomes_bat]
            validacao = validar_espectro(pilotos_bat)
            baterias.append({"id": b["id"], "nome": b["nome"], "fase": b["fase"],
                             "liberada": bool(b["liberada"]),
                             "espectro": validacao,
                             "resultados": [{"posicao": r["posicao"], "nome": r["nome"],
                                             "pontos": r["pontos"]} for r in resultados]})
        return {"campeonato": {"id": camp["id"], "nome": camp["nome"],
                               "numero_provas": camp["numero_provas"],
                               "pilotos_por_prova": camp["pilotos_por_prova"],
                               "drop_rounds": camp["drop_rounds"],
                               "bonus_pole": camp["bonus_pole"],
                               "bonus_melhor_volta": camp["bonus_melhor_volta"]},
                "inscritos": inscricoes, "baterias": baterias,
                "pilotos": [{"id": p["id"], "nome": p["nome"]}
                            for p in self.banco.listar_pilotos()]}

    def inscrever_piloto(self, campeonato_id: int, piloto_id: int,
                         transponder=None, frequencia=None) -> bool:
        return self.banco.inscrever(campeonato_id, piloto_id, transponder, frequencia)

    def gerar_heats_campeonato(self, campeonato_id: int, num_finais: int = 1,
                               numero_etapa: Optional[int] = None) -> Dict:
        camp = self.banco.campeonato(campeonato_id)
        if not camp:
            raise ValueError("campeonato não encontrado")
        inscricoes = self.banco.listar_inscricoes(campeonato_id)
        if not inscricoes:
            raise ValueError("campeonato sem inscritos")
        # etapa (reusa a informada ou cria a próxima)
        etapas = self.banco.listar_etapas(campeonato_id)
        if numero_etapa:
            etapa_id = self.banco.criar_etapa(campeonato_id, numero_etapa)
        else:
            proxima = (etapas[-1]["numero"] + 1) if etapas else 1
            etapa_id = self.banco.criar_etapa(campeonato_id, proxima)

        pilotos = [PilotoCamp(piloto_id=i["piloto_id"], nome=i["nome"],
                              transponder=i["transponder"], frequencia=i["frequencia"],
                              pontos_ranking=i["pontos_ranking"])
                   for i in inscricoes]
        heats, finais = gerar_heats(pilotos, int(camp["pilotos_por_prova"]), num_finais)

        saida = {"etapa_id": etapa_id, "baterias": [], "bloqueadas": 0}
        for heat in heats + finais:
            bat_id = self.banco.criar_bateria(etapa_id, heat.nome,
                                              "heat" if heat.nome.startswith("Heat")
                                              else "final")
            validacao = validar_espectro(heat.pilotos)
            if not validacao["ok"]:
                saida["bloqueadas"] += 1
            saida["baterias"].append({
                "id": bat_id, "nome": heat.nome,
                "pilotos": [{"piloto_id": p.piloto_id, "nome": p.nome,
                             "transponder": p.transponder, "frequencia": p.frequencia}
                            for p in heat.pilotos],
                "espectro": validacao})
        self.publicar("campeonato", {"msg": "heats gerados"})
        return saida

    def lancar_resultado_bateria(self, bateria_id: int,
                                 resultados: Optional[List[Dict]] = None) -> Dict:
        """Lança resultado: usa a classificação ao vivo (ou lista manual)."""
        if resultados is None:
            if not self.motor:
                raise RuntimeError("nenhuma sessão ativa para lançar resultado")
            if self.sessao_simulacao:
                raise RuntimeError("sessão de simulação — resultado de teste, "
                                   "não vale para campeonato")
            resultados = [{"nome": l.nome, "piloto_id": l.piloto_id,
                           "posicao": l.posicao,
                           "melhor_volta_us": int(l.melhor_volta_us or 0)}
                          for l in self.motor.classificacao()]
        # regulamento do campeonato da bateria
        row = self.banco.conn.execute(
            "SELECT c.* FROM baterias b JOIN etapas e ON e.id = b.etapa_id"
            " JOIN campeonatos c ON c.id = e.campeonato_id WHERE b.id = ?",
            (bateria_id,)).fetchone()
        if not row:
            raise ValueError("bateria não encontrada")
        reg = self._regulamento(row)
        nome_para_id = {i["nome"]: i["piloto_id"]
                        for i in self.banco.listar_inscricoes(row["id"])}
        lancados = 0
        for r in resultados:
            piloto_id = r.get("piloto_id") or nome_para_id.get(r.get("nome"))
            if piloto_id is None:
                continue
            melhor = r.get("melhor_volta_us") or 0
            melhor_abs = min((x.get("melhor_volta_us") or 0 for x in resultados), default=0)
            pole = r.get("posicao") == 1
            mv = bool(melhor and melhor == melhor_abs)
            pontos = calcular_pontos(r["posicao"], reg, pole=pole and reg.bonus_pole > 0,
                                     melhor_volta=mv and reg.bonus_melhor_volta > 0)
            self.banco.registrar_resultado(bateria_id, piloto_id, r["posicao"],
                                           pontos, melhor if melhor else None, int(pole))
            lancados += 1
        self.publicar("campeonato", {"msg": f"resultado lançado ({lancados} pilotos)"})
        return {"lancados": lancados}

    def ranking_campeonato(self, campeonato_id: int) -> List[Dict]:
        camp = self.banco.campeonato(campeonato_id)
        if not camp:
            raise ValueError("campeonato não encontrado")
        reg = self._regulamento(camp)
        return ranking_geral(self.banco.resultados_campeonato(campeonato_id), reg)

    # ---------------------------------------------------------------- sync de pilotos (CTAD)
    def _exigir_sync(self):
        if not self.sincronizador.configurado:
            raise ErroAuth("sync não configurado - informe e-mail/senha do CTAD")

    def sync_pilotos_site(self, preview: bool = True) -> Dict:
        """Lista (ou importa) os pilotos do CTAD. `preview=True` só simula."""
        self._exigir_sync()
        r = self.sincronizador.importar_pilotos(preview=preview)
        if not preview:
            self.publicar("pilotos", {"msg": "pilotos sincronizados com o CTAD"})
            self.publicar("sync", {"msg": "pilotos importados do site"})
        return r

    def sync_exportar_piloto(self, piloto_id: int) -> Dict:
        """Cria um piloto do app no CTAD (não sobrescreve)."""
        self._exigir_sync()
        r = self.sincronizador.exportar_piloto(piloto_id)
        self.publicar("sync", {"msg": f"piloto exportado: {r.get('nome', piloto_id)}"})
        return r

    def sync_importar_campeonato(self, campeonato_id: int, chave: str,
                                 preview: bool = True) -> Dict:
        """Traz configuração (chaves!) e inscritos de um campeonato do CTAD."""
        self._exigir_sync()
        r = self.sincronizador.importar_campeonato(chave, campeonato_id, preview=preview)
        if not preview:
            self.publicar("pilotos", {"msg": "inscritos importados do CTAD"})
            self.publicar("campeonato", {"msg": f"campeonato '{chave}' sincronizado"})
        return r

    # ---------------------------------------------------------------- ponte CTAD (plano local)
    def ctad_campeonato_previar(self, chave: str) -> Dict:
        """Prévia da config de um campeonato do CTAD, para o plano de etapas local.

        Mostra o que o site usa nas Chaves A/B/C (``pilotosPorChave`` e
        ``inverterSegundaBateria``) sem precisar criar campeonato no KChrono.
        """
        if not self.sincronizador.configurado:
            raise ErroAuth("sync não configurado - informe e-mail/senha do CTAD")
        return self.sincronizador.campeonato_site(chave)

    # ---------------------------------------------------------------- histórico (Central de Voltas)
    def historico(self) -> List[Dict]:
        saida = []
        for s in self.banco.listar_sessoes():
            if not s["n_voltas"]:
                continue
            saida.append({
                "id": s["id"], "tipo": s["tipo"], "estado": s["estado"],
                "inicio": s["inicio"], "fim": s["fim"],
                "simulacao": bool(s["simulacao"]),
                "voltas": s["n_voltas"], "pilotos": s["n_pilotos"],
                "melhor_s": round(s["melhor_us"] / 1_000_000, 3)
                if s["melhor_us"] else None})
        return saida

    def historico_sessao(self, sessao_id: str) -> Dict:
        rows = self.banco.voltas_da_sessao_detalhe(sessao_id)
        por: Dict[str, list] = {}
        for r in rows:
            por.setdefault(r["piloto"], []).append(
                {"numero": r["numero"], "tempo": round(r["tempo_us"] / 1e6, 3),
                 "recorde": bool(r["melhor"])})
        pilotos = sorted(por.items(), key=lambda kv: -len(kv[1]))
        max_voltas = max((len(vs) for vs in por.values()), default=0)
        melhor_geral = min((v["tempo"] for vs in por.values() for v in vs), default=None)
        return {"sessao_id": sessao_id,
                "simulacao": self.banco.sessao_e_simulacao(sessao_id),
                "max_voltas": max_voltas,
                "melhor_geral": melhor_geral,
                "pilotos": [{"nome": n, "voltas": [{"numero": v["numero"],
                                                   "tempo": v["tempo"]}
                                                  for v in vs]}
                            for n, vs in pilotos]}

    # ---------------------------------------------------------------- auditoria (CTAD)
    def _cliente_ctad_auditoria(self):
        if self.sincronizador and self.sincronizador.cliente:
            return self.sincronizador.cliente
        cfg = self.config
        if not (cfg.get("email") and cfg.get("password")):
            raise ErroAuth("Configure e-mail/senha do CTAD no Admin → Uploads & Sync para auditar baterias.")
        cliente = CtadClient(cfg)
        cliente.login()
        if self.sincronizador:
            self.sincronizador.cliente = cliente
        return cliente

    def listar_baterias_auditoria(self) -> List[Dict]:
        cliente = self._cliente_ctad_auditoria()
        try:
            baterias = cliente.rtdb_get("baterias") or {}
        except Exception:
            baterias = {}
        saida: List[Dict] = []
        for chave, reg in baterias.items():
            reg = reg or {}
            saida.append({
                "chave": chave,
                "sessao": reg.get("sessao") or chave,
                "pistaId": reg.get("pistaId") or "",
                "id": reg.get("id") or "",
                "uploadedAt": reg.get("uploadedAt") or 0,
                "origem": reg.get("origem") or "",
                "dados_n": len(reg.get("dados") or []),
            })
        saida.sort(key=lambda x: x.get("uploadedAt") or 0, reverse=True)
        return saida

    def _recalcular_dados(self, dados: List[Dict]) -> List[Dict]:
        for d in (dados or []):
            laps: List[float] = []
            for l in (d.get("laps") or []):
                try:
                    if l is None or l == "":
                        continue
                    v = float(l)
                    if v > 0:
                        laps.append(round(v, 3))
                except Exception:
                    continue
            d["laps"] = laps
            n = len(laps)
            d["voltasTotais"] = n
            if n == 0:
                d["melhorVoltaVal"] = None
                d["melhorVoltaTxt"] = "-"
                d["mediaVal"] = None
                d["mediaTxt"] = "-"
                d["desvioVal"] = None
                d["desvio"] = "-"
                continue
            melhor = min(laps)
            media = sum(laps) / n
            if n > 0:
                desvio = (sum((t - media) ** 2 for t in laps) / n) ** 0.5
            else:
                desvio = 0.0
            d["melhorVoltaVal"] = round(melhor, 3)
            d["melhorVoltaTxt"] = f"{melhor:.3f}s".replace(".", ",")
            d["mediaVal"] = round(media, 3)
            d["mediaTxt"] = f"{media:.3f}s".replace(".", ",")
            d["desvioVal"] = round(desvio, 3)
            d["desvio"] = f"±{desvio:.3f}s".replace(".", ",")

        dados_sorted = sorted(dados or [], key=lambda x: (-(x.get("voltasTotais") or 0), x.get("melhorVoltaVal") if x.get("melhorVoltaVal") is not None else 999999))
        for i, d in enumerate(dados_sorted, start=1):
            d["pos"] = f"{i}º"

        return dados_sorted

    def obter_bateria_auditoria(self, chave: str) -> Dict:
        cliente = self._cliente_ctad_auditoria()
        reg = cliente.rtdb_get(f"baterias/{chave}") or {}
        return {"chave": chave, "registro": reg}

    def salvar_bateria_auditoria(self, chave: str, dados_body: Dict) -> Dict:
        cliente = self._cliente_ctad_auditoria()
        reg = dados_body.get("registro") or dados_body
        if "dados" not in reg:
            raise ValueError("registro inválido")
        dados = reg.get("dados") or []
        dados = self._recalcular_dados(dados)
        reg["dados"] = dados

        try:
            resumo = gerar_resumo(reg)
            cliente.rtdb_put(f"publicResumo/baterias/{chave}", resumo)
        except Exception:
            pass
        cliente.rtdb_put(f"baterias/{chave}", reg)
        self.publicar("sync", {"msg": f"Bateria {chave} atualizada na auditoria"})
        return {"ok": True, "chave": chave}

    # ---------------------------------------------------------------- snapshot
    def snapshot(self) -> Dict:
        motor_estado = self.motor.estado.value if self.motor else "parado"
        tempo_sessao = self.tempo_sessao_s()
        sem_dados_s = None
        if self.conectado and self._ultimo_rx_us:
            sem_dados_s = (agora_monotonic_us() - self._ultimo_rx_us) / 1e6
        return {
            "decoder": {"conectado": self.conectado,
                        "tipo": self.config.get("decoder_tipo", "p3"),
                        "host": getattr(self.driver, "host",
                                        getattr(self.driver, "endereco", None)),
                        "porta": getattr(self.driver, "porta",
                                         getattr(self.driver, "porta_usada", None)),
                        "status": self._ultimo_status,
                        "sistema": getattr(self.driver, "sistema", None),
                        "sim_velocidade": self.config.get("sim_velocidade"),
                        "segundos_sem_dados": sem_dados_s,
                        "canais": getattr(self.driver, "canais_ativos", None),
                        "rx": dict(getattr(self.driver, "stats", {}) or {})},
            "sessao": {"id": self.sessao_id, "estado": motor_estado,
                       "simulacao": self.sessao_simulacao,
                       "pausada": self.pausado, "tempo_s": tempo_sessao,
                       "restante_s": self.restante_sessao_s(),
                       "regressiva": self.restante_sessao_s() is not None,
                       "parametros": self.parametros},
            "pista": self.estado_pista(),
            "tracada": self.tracado_pista(),
            "contadores": self.contadores,
            "classificacao": self._classificacao() if self.motor else [],
            "voltas": self.dados_voltas(),
            "telao": self.telao_colunas(),
            "eventos": self.eventos[-30:],
            "campeonato": self.campeonato_estado(),
        }


def formatar(tempo_us) -> str:
    if tempo_us is None:
        return "-"
    total_s = tempo_us / 1_000_000
    return f"{int(total_s//60)}:{total_s % 60:06.3f}"
