"""Asistente conversacional administrativo con Google Gemini y Function Calling nativo."""
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import re
import json
import time
import unicodedata
from types import SimpleNamespace
from threading import Lock
from typing import Any, Callable
from zoneinfo import ZoneInfo

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
import httpx

logger = logging.getLogger(__name__)

MODEL_NAME = "gemini-2.5-flash-lite"
FALLBACK_MODELS = ("gemini-2.5-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite")
TEMPERATURE = 0.2
MAX_HISTORY_MESSAGES = 6
MAX_TOOL_ROUNDS = 3
MAX_OUTPUT_TOKENS = 150
MAX_ID = 9223372036854775807
MEXICO_TZ = ZoneInfo("America/Mexico_City")
CATALOG_TTL_SECONDS = 600
_catalog_lock = Lock()
_catalog_expires_at = 0.0
_catalog_value: dict[str, Any] | None = None

_DIAS_SEMANA_ES = (
    "lunes",
    "martes",
    "miércoles",
    "jueves",
    "viernes",
    "sábado",
    "domingo",
)
_MESES_ES = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)


def _parse_positive_int(valor: Any, nombre_campo: str) -> int:
    """Valida que un identificador proporcionado sea un entero positivo dentro de rango."""
    if isinstance(valor, bool):
        raise ValueError(f"El identificador {nombre_campo} no es válido.")
    texto = str(valor or "").strip()
    if not re.fullmatch(r"\d{1,19}", texto):
        raise ValueError(f"El identificador {nombre_campo} debe ser un número entero positivo.")
    numero = int(texto)
    if not 1 <= numero <= MAX_ID:
        raise ValueError(f"El identificador {nombre_campo} está fuera de rango.")
    return numero


def get_gemini_client() -> genai.Client | None:
    """Devuelve el cliente oficial, creado una sola vez al importar el módulo."""
    return GEMINI_CLIENT


def _crear_cliente_gemini() -> genai.Client | None:
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None
    try:
        return genai.Client(api_key=api_key)
    except Exception as exc:
        logger.warning("No se pudo inicializar Gemini: %s", type(exc).__name__)
        return None


GEMINI_CLIENT = _crear_cliente_gemini()


def construir_system_prompt(
    usuario: dict[str, Any],
    ahora: datetime | None = None,
    catalogo_json: str = "{}",
) -> str:
    """Construye el system prompt administrativo con contexto temporal dinámico."""
    actual = ahora.astimezone(MEXICO_TZ) if ahora else datetime.now(MEXICO_TZ)
    dia_semana = _DIAS_SEMANA_ES[actual.weekday()]
    mes = _MESES_ES[actual.month - 1]
    fecha_iso = actual.strftime("%Y-%m-%d")
    hora_actual = actual.strftime("%H:%M")
    rol = str(usuario.get("rol") or "paciente").strip().lower()
    nombre = str(usuario.get("nombre") or "Usuario").strip()

    return (
        "Eres el asistente administrativo de Asist-me. Responde en español con máximo 1 o 2 oraciones cortas "
        "y menos de 35 palabras. Ve directo al punto: sin saludos largos, despedidas ni relleno.\n"
        "Si el mensaje consiste solo en un saludo o cortesía, responde en máximo 10 palabras y no invoques herramientas. "
        "Si contiene una solicitud real junto al saludo, atiende la solicitud normalmente.\n"
        "Pide solo un dato faltante por turno, con una pregunta directa. Limítate a gestionar citas médicas; "
        "no des explicaciones médicas ni consejos de salud.\n"
        f"Fecha y hora local: {dia_semana} {actual.day} de {mes} de {actual.year}, {hora_actual} "
        f"({fecha_iso}, America/Mexico_City). Usuario: {nombre}; rol: {rol}.\n\n"
        "Puedes orientar sobre Asist-me, disponibilidad y citas del usuario autenticado. Usa el catálogo real "
        "incluido abajo para médicos, especialidades, servicios y precios; nunca inventes resultados. "
        "No accedas ni reveles expedientes, notas clínicas o datos de otras personas.\n"
        "No diagnostiques, interpretes síntomas ni recomiendes medicamentos, dosis o tratamientos. Para consultas "
        "clínicas, indica brevemente que solo puedes ayudar con citas.\n"
        "Interpreta fechas relativas usando la fecha local indicada.\n"
        "Antes de agendar, cancelar o solicitar una reprogramación, NO ejecutes la acción. Para agendar, primero "
        "confirma que el usuario eligió servicio_id del catálogo; informa su costo. Si no lo eligió, muestra opciones "
        "con precio y pregunta cuál prefiere. Después presenta Médico, Especialidad, Servicio, Costo total, Fecha, "
        "Hora y Motivo; pide confirmación explícita. Solo ejecuta en un mensaje posterior que confirme claramente "
        "después de ver ese resumen, usando exactamente esos mismos datos. Si falta servicio, precio o confirmación, "
        "no llames a agendar_cita.\n\n"
        "FORMATO: Evita párrafos largos y texto en una sola línea. Para confirmar una cita usa exactamente este esquema, "
        "con una línea en blanco después del título y cada dato en su propia línea:\n"
        "Revisa los datos de tu cita:\n\n"
        "• Médico: [nombre]\n• Especialidad: [especialidad]\n• Fecha: [día y fecha]\n"
        "• Servicio: [servicio]\n• Costo total: [$precio MXN]\n• Hora: [hora]\n• Motivo: [motivo]\n\n"
        "¿Confirmas que la agende? Responde: Sí, confirmar.\n"
        "No uses Markdown con asteriscos. En respuestas normales, usa 1 o 2 frases y menos de 35 palabras.\n\n"
        f"CATÁLOGO (JSON): {catalogo_json}"
    )


def respuesta_administrativa_fallback(mensaje: str) -> str:
    """Respuesta administrativa segura cuando la API de IA no está configurada o no responde."""
    texto_lower = (mensaje or "").lower()
    if "receta" in texto_lower or "medic" in texto_lower or "síntoma" in texto_lower or "sintoma" in texto_lower:
        return (
            "Soy un asistente administrativo: no emito recetas, diagnósticos ni indicaciones de medicamentos. "
            "Consulta a tu médico para atención clínica."
        )
    if "cita" in texto_lower or "agendar" in texto_lower:
        return "Para agendar una cita, usa 'Nueva cita' o 'Agendar cita' y elige médico y horario disponible."
    if "espacio" in texto_lower or "disponib" in texto_lower or "horario" in texto_lower:
        return "Consulta los horarios de cada médico al agendar. Las horas corresponden a la zona horaria del consultorio."
    if "hola" in texto_lower or "buenos" in texto_lower:
        return "¡Hola! Soy el asistente administrativo de Asist-me. Puedo orientarte sobre citas y horarios."
    return (
        "Puedo orientarte sobre citas, médicos y horarios en Asist-me. "
        "No realizo diagnósticos ni emito recetas; para consultas clínicas, contacta a tu médico."
    )


def cargar_historial_chat(
    supabase_client: Any,
    usuario_id: Any,
    limit: int = MAX_HISTORY_MESSAGES,
) -> list[types.Content]:
    """Recupera los últimos mensajes del usuario desde historial_chat en orden cronológico."""
    if not supabase_client or not usuario_id:
        return []
    try:
        resp = (
            supabase_client.table("historial_chat")
            .select("id, mensaje_usuario, respuesta_bot")
            .eq("usuario_id", usuario_id)
            .order("id", desc=True)
            .limit(limit)
            .execute()
        )
        rows = getattr(resp, "data", None)
        if not isinstance(rows, list):
            return []
    except Exception as exc:
        logger.warning("No se pudo recuperar historial_chat: %s", type(exc).__name__)
        return []

    contents: list[types.Content] = []
    for row in reversed(rows):
        if not isinstance(row, dict):
            continue
        msg_usuario = row.get("mensaje_usuario")
        msg_bot = row.get("respuesta_bot")
        if isinstance(msg_usuario, str) and msg_usuario.strip():
            contents.append(
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=msg_usuario.strip())],
                )
            )
        if isinstance(msg_bot, str) and msg_bot.strip():
            contents.append(
                types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=msg_bot.strip())],
                )
            )
    return contents


def obtener_catalogo_cache(servicios_backend: dict[str, Callable[..., Any]]) -> dict[str, Any]:
    """Cachea médicos, especialidades y servicios/precios durante diez minutos."""
    global _catalog_expires_at, _catalog_value
    ahora = time.monotonic()
    with _catalog_lock:
        if _catalog_value is not None and ahora < _catalog_expires_at:
            return _catalog_value
        try:
            datos_medicos = servicios_backend["listar_especialidades_y_medicos"]()
            servicios = servicios_backend["listar_servicios"]()
            if not isinstance(datos_medicos, dict):
                datos_medicos = {}
            medicos = datos_medicos.get("medicos") or []
            especialidades = datos_medicos.get("especialidades") or []
            catalogo = {
                "especialidades": [
                    {"id": item.get("id"), "nombre": item.get("nombre")}
                    for item in especialidades if isinstance(item, dict)
                ],
                "medicos": [
                    {"id": item.get("id"), "nombre": item.get("nombre"),
                     "especialidad": item.get("especialidad")}
                    for item in medicos if isinstance(item, dict)
                ],
                "servicios": [
                    {key: item.get(key) for key in (
                        "id", "medico_id", "servicio", "precio", "medico", "especialidad"
                    )}
                    for item in (servicios or []) if isinstance(item, dict)
                ],
            }
            _catalog_value = catalogo
            _catalog_expires_at = ahora + CATALOG_TTL_SECONDS
            return catalogo
        except Exception as exc:
            logger.warning("No se pudo actualizar el catálogo del chatbot: %s", type(exc).__name__)
            return _catalog_value or {"especialidades": [], "medicos": [], "servicios": []}


def _normalizar_texto(valor: Any) -> str:
    texto = unicodedata.normalize("NFD", str(valor or "").lower())
    return "".join(caracter for caracter in texto if unicodedata.category(caracter) != "Mn")


def _confirmacion_explicita(mensaje: str) -> bool:
    texto = _normalizar_texto(mensaje).strip(" \t\r\n.!¡¿?'“”\"")
    return texto in {"si", "si confirmar", "confirmo", "confirmar", "si, confirmar", "adelante, confirma"}


def _resumen_previo_coincide(
    historial: list[types.Content],
    datos: dict[str, Any],
) -> bool:
    if not historial or historial[-1].role != "model":
        return False
    texto = _normalizar_texto(" ".join(
        parte.text for parte in (historial[-1].parts or []) if getattr(parte, "text", None)
    ))
    etiquetas = ("medico:", "especialidad:", "servicio:", "costo total:", "fecha:", "hora:", "motivo:")
    valores = (
        datos.get("medico"), datos.get("especialidad"), datos.get("servicio"),
        datos.get("precio"), datos.get("fecha_local"), datos.get("hora_local"), datos.get("motivo"),
    )
    return (
        all(etiqueta in texto for etiqueta in etiquetas)
        and "confirm" in texto
        and all(_normalizar_texto(valor) in texto for valor in valores if valor not in (None, ""))
    )


def _formatear_resumen_cita(datos: dict[str, Any]) -> str:
    fecha = datetime.strptime(datos["fecha_local"], "%Y-%m-%d").date()
    fecha_texto = (
        f"{_DIAS_SEMANA_ES[fecha.weekday()]} {fecha.day} de "
        f"{_MESES_ES[fecha.month - 1]} de {fecha.year} ({fecha.isoformat()})"
    )
    return (
        "Revisa los datos de tu cita:\n\n"
        f"• Médico: {datos['medico']}\n"
        f"• Especialidad: {datos['especialidad']}\n"
        f"• Servicio: {datos['servicio']}\n"
        f"• Costo total: ${datos['precio']} MXN\n"
        f"• Fecha: {fecha_texto}\n"
        f"• Hora: {datos['hora_local']}\n"
        f"• Motivo: {datos['motivo']}\n\n"
        "¿Confirmas que la agende? Responde: Sí, confirmar."
    )


def crear_herramientas_usuario(
    usuario: dict[str, Any],
    servicios_backend: dict[str, Callable[..., Any]],
    catalogo: dict[str, Any] | None = None,
    historial: list[types.Content] | None = None,
    mensaje_actual: str = "",
) -> list[Callable[..., dict[str, Any]]]:
    """Crea las herramientas de Function Calling vinculadas al usuario autenticado."""

    def listar_especialidades_y_medicos(especialidad: str | None = None) -> dict[str, Any]:
        """Lista las especialidades médicas y los médicos registrados en Asist-me.

        Args:
            especialidad: Nombre opcional de especialidad para filtrar médicos (ej. 'Cardiología').
        """
        try:
            datos = servicios_backend["listar_especialidades_y_medicos"](especialidad)
            return {"ok": True, **datos}
        except ValueError as err:
            return {"ok": False, "error": str(err)}
        except Exception:
            return {"ok": False, "error": "No se pudieron consultar los médicos en este momento."}

    def listar_servicios() -> dict[str, Any]:
        """Lista los servicios médicos publicados con su descripción, precio, médico y especialidad."""
        try:
            servicios = servicios_backend["listar_servicios"]()
            return {"ok": True, "servicios": servicios}
        except Exception:
            return {"ok": False, "error": "No se pudieron consultar los servicios en este momento."}

    def consultar_disponibilidad(medico_id: str, fecha: str) -> dict[str, Any]:
        """Consulta los horarios disponibles de un médico para una fecha específica.

        Args:
            medico_id: ID numérico del médico obtenido al listar médicos.
            fecha: Fecha a consultar en formato YYYY-MM-DD.
        """
        try:
            medico_id_int = _parse_positive_int(medico_id, "medico_id")
            fecha_limpia = str(fecha or "").strip()
            datos = servicios_backend["consultar_disponibilidad"](medico_id_int, fecha_limpia)
            return {"ok": True, **datos}
        except ValueError as err:
            return {"ok": False, "error": str(err)}
        except Exception:
            return {"ok": False, "error": "No se pudo consultar la disponibilidad del médico."}

    def consultar_mis_citas(estado: str | None = None) -> dict[str, Any]:
        """Consulta las citas médicas pertenecientes únicamente al usuario autenticado.

        Args:
            estado: Filtro opcional de estado (pendiente, confirmada, cancelada, reprogramada, rechazada, completada).
        """
        try:
            citas = servicios_backend["consultar_mis_citas"](usuario, estado)
            return {"ok": True, "citas": citas}
        except ValueError as err:
            return {"ok": False, "error": str(err)}
        except Exception:
            return {"ok": False, "error": "No se pudieron consultar tus citas en este momento."}

    def agendar_cita(
        servicio_id: str,
        medico_id: str,
        fecha_local: str,
        hora_local: str,
        motivo: str,
    ) -> dict[str, Any]:
        """Agenda una nueva cita médica para el paciente autenticado en horario local del consultorio.

        Ejecutar únicamente después de mostrar el resumen y recibir confirmación explícita del usuario.

        Args:
            servicio_id: ID del servicio seleccionado en el catálogo; necesario para informar y guardar su precio.
            medico_id: ID numérico del médico que ofrece ese servicio.
            fecha_local: Fecha de la cita en formato YYYY-MM-DD.
            hora_local: Hora de inicio en formato HH:MM (24 horas).
            motivo: Motivo administrativo o razón breve de la consulta.
        """
        if usuario.get("rol") != "paciente":
            return {
                "ok": False,
                "error": "Solo las cuentas de paciente pueden agendar nuevas citas desde el chat.",
            }
        try:
            servicio_id_int = _parse_positive_int(servicio_id, "servicio_id")
            medico_id_int = _parse_positive_int(medico_id, "medico_id")
            fecha_limpia = str(fecha_local or "").strip()
            hora_limpia = str(hora_local or "").strip()
            motivo_limpio = str(motivo or "").strip()
            datetime.strptime(fecha_limpia, "%Y-%m-%d")
            datetime.strptime(hora_limpia, "%H:%M")
            if not motivo_limpio:
                return {"ok": False, "error": "El motivo de la cita es obligatorio."}
            servicio = next((item for item in (catalogo or {}).get("servicios", [])
                             if str(item.get("id")) == str(servicio_id_int)
                             and str(item.get("medico_id")) == str(medico_id_int)), None)
            if servicio is None:
                return {"ok": False, "error": "Elige un servicio disponible para ese médico."}
            resumen = {
                "medico": servicio.get("medico") or f"Médico #{medico_id_int}",
                "especialidad": servicio.get("especialidad") or "Especialidad no disponible",
                "servicio": servicio.get("servicio") or "Servicio",
                "precio": str(servicio.get("precio") or "0.00"),
                "fecha_local": fecha_limpia,
                "hora_local": hora_limpia,
                "motivo": motivo_limpio,
            }
            if not (
                _confirmacion_explicita(mensaje_actual)
                and _resumen_previo_coincide(historial or [], resumen)
            ):
                return {"ok": False, "requiere_confirmacion": True, "resumen": resumen}
            payload, status = servicios_backend["agendar_cita"](
                usuario,
                {
                    "medico_id": medico_id_int,
                    "servicio_id": servicio_id_int,
                    "fecha_local": fecha_limpia,
                    "hora_local": hora_limpia,
                    "motivo": motivo_limpio,
                },
            )
            if status in (200, 201):
                return {
                    "ok": True,
                    "servicio": servicio.get("servicio"),
                    "costo": servicio.get("precio"),
                    **payload,
                }
            return {"ok": False, "error": payload.get("error", "No se pudo agendar la cita.")}
        except ValueError as err:
            return {"ok": False, "error": str(err)}
        except Exception:
            return {"ok": False, "error": "Ocurrió un error al agendar la cita."}

    def cancelar_cita(cita_id: str, motivo: str) -> dict[str, Any]:
        """Cancela una cita existente perteneciente al usuario autenticado.

        Ejecutar únicamente después de mostrar el resumen y recibir confirmación explícita del usuario.

        Args:
            cita_id: ID numérico de la cita a cancelar.
            motivo: Motivo breve de la cancelación indicado por el usuario.
        """
        motivo_limpio = str(motivo or "").strip()
        if not motivo_limpio:
            return {"ok": False, "error": "Indica un motivo breve para cancelar la cita."}
        try:
            cita_id_int = _parse_positive_int(cita_id, "cita_id")
            payload, status = servicios_backend["cancelar_cita"](usuario, cita_id_int)
            if status == 200:
                return {"ok": True, "motivo_registrado": motivo_limpio, **payload}
            return {"ok": False, "error": payload.get("error", "No se pudo cancelar la cita.")}
        except ValueError as err:
            return {"ok": False, "error": str(err)}
        except Exception:
            return {"ok": False, "error": "Ocurrió un error al cancelar la cita."}

    def solicitar_reprogramacion(
        cita_id: str,
        nueva_fecha: str,
        nueva_hora: str,
        motivo: str,
    ) -> dict[str, Any]:
        """Solicita o propone la reprogramación de una cita existente del usuario autenticado.

        Ejecutar únicamente después de mostrar el resumen y recibir confirmación explícita del usuario.

        Args:
            cita_id: ID numérico de la cita a reprogramar.
            nueva_fecha: Nueva fecha deseada en formato YYYY-MM-DD.
            nueva_hora: Nueva hora deseada en formato HH:MM (24 horas).
            motivo: Motivo de la reprogramación.
        """
        motivo_limpio = str(motivo or "").strip()
        if not motivo_limpio:
            return {"ok": False, "error": "Indica el motivo de la reprogramación."}
        try:
            cita_id_int = _parse_positive_int(cita_id, "cita_id")
            payload, status = servicios_backend["solicitar_reprogramacion"](
                usuario,
                cita_id_int,
                str(nueva_fecha or "").strip(),
                str(nueva_hora or "").strip(),
                motivo_limpio,
            )
            if status in (200, 201):
                return {"ok": True, **payload}
            return {"ok": False, "error": payload.get("error", "No se pudo solicitar la reprogramación.")}
        except ValueError as err:
            return {"ok": False, "error": str(err)}
        except Exception:
            return {"ok": False, "error": "Ocurrió un error al solicitar la reprogramación."}

    return [
        consultar_disponibilidad,
        consultar_mis_citas,
        agendar_cita,
        cancelar_cita,
        solicitar_reprogramacion,
    ]


def _extraer_contenido_modelo(response: Any, function_calls: list[Any]) -> types.Content:
    """Obtiene el Content del candidato manteniendo metadatos (p. ej. thought_signature) si existen."""
    candidates = getattr(response, "candidates", None) or []
    if candidates:
        content = getattr(candidates[0], "content", None)
        if content is not None:
            return content
    return types.Content(
        role="model",
        parts=[
            types.Part.from_function_call(
                name=fc.name,
                args=dict(getattr(fc, "args", None) or {}),
            )
            for fc in function_calls
        ],
    )


def _mensaje_error_gemini(exc: Exception) -> str | None:
    """Mapea excepciones de cuota, red y timeout a mensajes amigables para React."""
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        detail = str(exc).lower()
        if code == 429 or "resource_exhausted" in detail or "quota" in detail:
            return (
                "El asistente de IA superó temporalmente el límite de consultas. "
                "Por favor intenta de nuevo en unos segundos o gestiona tus citas desde el panel."
            )
        logger.warning("Gemini API error (%s)", code)
        return (
            "El asistente de IA no está disponible en este momento. "
            "Puedes consultar médicos y gestionar tus citas directamente desde el panel."
        )
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "El asistente de IA tardó demasiado en responder. Por favor intenta de nuevo en unos momentos."
    if isinstance(exc, (httpx.RequestError, ConnectionError, OSError)):
        return "No pude conectar con el servicio de IA en este momento. Intenta nuevamente más tarde."
    return None


def _modelos_candidatos() -> tuple[str, ...]:
    """Devuelve el orden de modelos Gemini Flash a intentar (principal + respaldo)."""
    override = (os.environ.get("GEMINI_MODEL") or "").strip()
    candidatos = [override] if override else []
    for nombre in (MODEL_NAME, *FALLBACK_MODELS):
        if nombre and nombre not in candidatos:
            candidatos.append(nombre)
    return tuple(candidatos)


def _generar_contenido(
    gemini_client: Any,
    contents: list[types.Content],
    config: Callable[[str], types.GenerateContentConfig],
    on_chunk: Callable[[str], None] | None = None,
) -> tuple[Any, str]:
    """Invoca el stream de Gemini y conserva las llamadas a herramientas para el flujo existente."""
    modelos = _modelos_candidatos()
    ultimo_error: Exception | None = None
    for idx, modelo in enumerate(modelos):
        try:
            stream = gemini_client.models.generate_content_stream(
                model=modelo,
                contents=contents,
                config=config(modelo),
            )
            textos: list[str] = []
            llamadas: dict[str, Any] = {}
            partes_modelo: list[Any] = []
            for chunk in stream:
                texto = getattr(chunk, "text", None)
                if texto:
                    textos.append(texto)
                    if on_chunk:
                        on_chunk(texto)
                for llamada in (getattr(chunk, "function_calls", None) or []):
                    nombre = getattr(llamada, "name", "")
                    if nombre:
                        llamadas[nombre] = llamada
                candidatos = getattr(chunk, "candidates", None) or []
                if candidatos:
                    contenido = getattr(candidatos[0], "content", None)
                    partes_modelo.extend(getattr(contenido, "parts", None) or [])
            respuesta = SimpleNamespace(text="".join(textos), function_calls=list(llamadas.values()))
            if partes_modelo:
                respuesta.candidates = [SimpleNamespace(
                    content=types.Content(role="model", parts=partes_modelo)
                )]
            return respuesta, modelo
        except genai_errors.APIError as err:
            code = getattr(err, "code", None)
            if code in (404, 503) and idx < len(modelos) - 1:
                logger.warning("Modelo %s no disponible (%s); intentando respaldo", modelo, code)
                ultimo_error = err
                continue
            raise
    if ultimo_error is not None:
        raise ultimo_error
    raise RuntimeError("No hay modelos Gemini configurados")


def _configuracion_modelo(
    modelo: str,
    usuario: dict[str, Any],
    herramientas: list[Callable[..., Any]] | None,
    catalogo_json: str,
) -> types.GenerateContentConfig:
    thinking = (
        types.ThinkingConfig(thinking_budget=0)
        if modelo.startswith("gemini-2.5-")
        else types.ThinkingConfig(thinking_level="low")
    )
    return types.GenerateContentConfig(
        system_instruction=construir_system_prompt(usuario, catalogo_json=catalogo_json),
        temperature=TEMPERATURE,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        thinking_config=thinking,
        tools=herramientas,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True)
        if herramientas else None,
    )


def procesar_mensaje_chatbot(
    usuario: dict[str, Any],
    mensaje: str,
    supabase_client: Any,
    servicios_backend: dict[str, Callable[..., Any]],
    client: Any = None,
    on_chunk: Callable[[str], None] | None = None,
) -> str:
    """Procesa un mensaje usando historial, Gemini Flash y Function Calling controlado."""
    gemini_client = client if client is not None else get_gemini_client()
    if gemini_client is None:
        return respuesta_administrativa_fallback(mensaje)

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="chatbot-prefetch") as executor:
        historial_future = executor.submit(cargar_historial_chat, supabase_client, usuario.get("id"))
        catalogo_future = executor.submit(obtener_catalogo_cache, servicios_backend)
        historial = historial_future.result()
        catalogo = catalogo_future.result()
    catalogo_json = json.dumps(catalogo, ensure_ascii=False, separators=(",", ":"))
    contents: list[types.Content] = [
        *historial[-(MAX_HISTORY_MESSAGES - 1):],
        types.Content(role="user", parts=[types.Part.from_text(text=mensaje)]),
    ]

    herramientas = crear_herramientas_usuario(
        usuario, servicios_backend, catalogo, historial=historial, mensaje_actual=mensaje
    )
    mapa_herramientas = {fn.__name__: fn for fn in herramientas}
    config = lambda modelo: _configuracion_modelo(modelo, usuario, herramientas, catalogo_json)

    try:
        modelo_activo = MODEL_NAME
        for _ in range(MAX_TOOL_ROUNDS):
            response, modelo_activo = _generar_contenido(gemini_client, contents, config, on_chunk)
            function_calls = getattr(response, "function_calls", None) or []
            if not function_calls:
                texto = (getattr(response, "text", None) or "").strip()
                return texto or respuesta_administrativa_fallback(mensaje)

            contents.append(_extraer_contenido_modelo(response, function_calls))
            response_parts: list[types.Part] = []
            for fc in function_calls:
                nombre_fn = getattr(fc, "name", "")
                args_fn = getattr(fc, "args", None) or {}
                fn = mapa_herramientas.get(nombre_fn)
                if fn is None:
                    resultado: dict[str, Any] = {
                        "ok": False,
                        "error": "Herramienta no permitida.",
                    }
                elif not isinstance(args_fn, dict):
                    resultado = {
                        "ok": False,
                        "error": "Los argumentos de la herramienta deben ser un objeto válido.",
                    }
                else:
                    try:
                        resultado = fn(**args_fn)
                    except TypeError:
                        resultado = {
                            "ok": False,
                            "error": "Parámetros inválidos o faltantes para ejecutar la acción.",
                        }
                    except Exception:
                        resultado = {
                            "ok": False,
                            "error": "No se pudo completar la operación solicitada.",
                        }
                if resultado.get("requiere_confirmacion"):
                    return _formatear_resumen_cita(resultado["resumen"])
                response_parts.append(
                    types.Part.from_function_response(
                        name=nombre_fn,
                        response={"result": resultado},
                    )
                )

            contents.append(types.Content(role="user", parts=response_parts))

        # Si se agotaron las rondas de herramientas, solicita una respuesta final sin herramientas.
        final_config = _configuracion_modelo(modelo_activo, usuario, None, catalogo_json)
        final_response, _ = _generar_contenido(
            gemini_client, contents,
            lambda _modelo: final_config,
            on_chunk,
        )
        texto_final = (getattr(final_response, "text", None) or "").strip()
        return texto_final or "Necesito un poco más de detalle para completar tu solicitud. ¿Cómo deseas continuar?"
    except Exception as exc:
        amigable = _mensaje_error_gemini(exc)
        if amigable:
            return amigable
        logger.warning("Error inesperado en chatbot_ai: %s", type(exc).__name__)
        return respuesta_administrativa_fallback(mensaje)
