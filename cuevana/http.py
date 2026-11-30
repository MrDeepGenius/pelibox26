"""Cliente HTTP resiliente basado en curl_cffi con control de tasa y reintentos."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from curl_cffi import requests as curl_requests
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from cuevana.config import Configuracion, obtener_configuracion

logger = logging.getLogger("cuevana.http")

MARCADORES_BLOQUEO = ("Just a moment", "cf-challenge", "Checking your browser")


class ErrorHTTP(Exception):
    """Error HTTP genérico recuperable mediante reintentos."""


class ErrorBloqueo(ErrorHTTP):
    """Error lanzado cuando Cloudflare o un WAF bloquea la petición."""


class ErrorNoEncontrado(Exception):
    """Error lanzado cuando el recurso devuelve HTTP 404."""


def _esperar_retry_after(estado: RetryCallState) -> float:
    """Calcula la espera respetando Retry-After si está adjunto a la excepción."""
    exc = estado.outcome.exception() if estado.outcome else None
    retry_after = getattr(exc, "retry_after", None)
    if isinstance(retry_after, (int, float)) and retry_after > 0:
        return float(retry_after)
    estrategia = wait_exponential_jitter(initial=1, max=4, jitter=1)
    return estrategia(estado)


class ClienteHTTP:
    """Cliente HTTP con rate limit global, semáforo de concurrencia y rotación de TLS."""

    def __init__(self, config: Configuracion | None = None) -> None:
        self.config = config or obtener_configuracion()
        self._lock_tasa = threading.Lock()
        self._semaforo = threading.Semaphore(self.config.max_concurrencia)
        self._ultima_peticion: float = 0.0
        self._indice_impersonate: int = 0
        self._sesion = curl_requests.Session()
        self._sesion.headers.update(
            {
                "Accept-Language": self.config.accept_language,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )

    def _esperar_turno(self) -> None:
        """Garantiza el intervalo mínimo global entre peticiones."""
        with self._lock_tasa:
            ahora = time.monotonic()
            transcurrido = ahora - self._ultima_peticion
            faltante = self.config.rate_limit_segundos - transcurrido
            if faltante > 0:
                time.sleep(faltante)
            self._ultima_peticion = time.monotonic()

    def _impersonate_actual(self) -> str:
        """Devuelve el perfil de navegador activo para curl_cffi."""
        perfiles = self.config.impersonates
        return perfiles[self._indice_impersonate % len(perfiles)]

    def _rotar_impersonate(self) -> str:
        """Rota al siguiente perfil de navegador tras detectar un bloqueo."""
        with self._lock_tasa:
            self._indice_impersonate += 1
            nuevo = self._impersonate_actual()
        logger.warning("Rotando perfil TLS de curl_cffi a: %s", nuevo)
        return nuevo

    @staticmethod
    def _parsear_retry_after(cabeceras: Any) -> float | None:
        """Extrae el valor numérico de Retry-After si existe."""
        valor = cabeceras.get("Retry-After") or cabeceras.get("retry-after")
        if valor and str(valor).strip().isdigit():
            return float(str(valor).strip())
        return None

    @staticmethod
    def _es_bloqueo(status_code: int, texto: str) -> bool:
        """Detecta respuestas de bloqueo por código HTTP o desafío Cloudflare."""
        if status_code in (403, 503):
            return True
        cabecera_html = texto[:4096]
        return any(marcador in cabecera_html for marcador in MARCADORES_BLOQUEO)

    def _peticion_unica(self, url: str) -> str:
        """Ejecuta una petición GET única respetando semáforo y rate limit."""
        perfil = self._impersonate_actual()
        with self._semaforo:
            self._esperar_turno()
            logger.debug("GET %s (impersonate=%s)", url, perfil)
            try:
                respuesta = self._sesion.get(
                    url,
                    impersonate=perfil,  # type: ignore[arg-type]
                    timeout=self.config.timeout_segundos,
                )
            except Exception as exc:
                logger.warning("Fallo de red en %s: %s", url, exc)
                raise ErrorHTTP(f"Error de red en {url}: {exc}") from exc

        status = respuesta.status_code
        texto = respuesta.text

        if status == 404:
            raise ErrorNoEncontrado(f"Recurso no encontrado (404): {url}")

        if status == 429:
            err = ErrorHTTP(f"Rate limit (429) en {url}")
            err.retry_after = self._parsear_retry_after(respuesta.headers)  # type: ignore[attr-defined]
            raise err

        if self._es_bloqueo(status, texto):
            self._rotar_impersonate()
            err_bloq = ErrorBloqueo(f"Bloqueo detectado ({status}) en {url}")
            err_bloq.retry_after = self._parsear_retry_after(respuesta.headers)  # type: ignore[attr-defined]
            raise err_bloq

        if status >= 500:
            raise ErrorHTTP(f"Error del servidor ({status}) en {url}")

        if status >= 400:
            raise ErrorHTTP(f"Error HTTP inesperado ({status}) en {url}")

        return texto

    def obtener_html(self, url: str) -> str:
        """Descarga el HTML de una URL con reintentos exponenciales (3 intentos, 1->4s)."""

        @retry(
            reraise=True,
            stop=stop_after_attempt(3),
            wait=_esperar_retry_after,
            retry=retry_if_exception_type(ErrorHTTP),
        )
        def _ejecutar() -> str:
            return self._peticion_unica(url)

        return _ejecutar()

    def cerrar(self) -> None:
        """Cierra la sesión HTTP subyacente."""
        self._sesion.close()

    def __enter__(self) -> ClienteHTTP:
        return self

    def __exit__(self, *args: object) -> None:
        self.cerrar()


def obtener_html_fallback_requests(url: str, config: Configuracion | None = None) -> str:
    """Fallback documentado usando requests estándar si curl_cffi no está disponible.

    Nota: requests estándar no imita huellas TLS de Chrome y puede ser bloqueado
    por Cloudflare. Usar solo en entornos donde curl_cffi no pueda compilarse.
    """
    import requests  # type: ignore[import-untyped]

    cfg = config or obtener_configuracion()
    cabeceras = {
        "User-Agent": cfg.user_agent,
        "Accept-Language": cfg.accept_language,
    }
    resp = requests.get(url, headers=cabeceras, timeout=cfg.timeout_segundos)
    resp.raise_for_status()
    return str(resp.text)
