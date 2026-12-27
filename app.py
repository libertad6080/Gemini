import hashlib
import hmac
import os
import threading
import time

import streamlit as st
from google import genai
from google.genai import types

# Requiere Streamlit >= 1.43 (st.chat_input con subida de archivos)

st.set_page_config(page_title="Consultas Técnicas IA", page_icon="💻", layout="centered")

# ==========================================
# CONFIGURACIÓN
# ==========================================
USUARIO = "mike"
_SAL = b"consultas-tech-v1"
# Contraseña guardada como hash (no en claro)
_HASH = "9810cf9d84517c9e33514d1e494078eb1d3d7bf9517db4e7b5de834c4d135c48"

# Modelo principal y reservas (si uno da 404 se prueba el siguiente).
# Se puede forzar uno concreto con GEMINI_MODEL en Secrets.
MODELO = "gemini-3.5-flash-lite"
# Solo modelos con capa gratuita y vigentes en la API de Gemini (dic. 2026). Se pasa al siguiente si el actual
# está saturado (503), sin cuota (429) o no existe (404).
MODELOS_RESERVA = ["gemini-3.1-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"]

INSTRUCCIONES = """Eres un asistente técnico especializado EXCLUSIVAMENTE en informática y tecnología:
programación, bases de datos, redes, sistemas operativos, servidores, ciberseguridad,
cloud, DevOps, hardware, electrónica de consumo, software, IA, administración de sistemas,
resolución de errores, configuración de equipos y herramientas, etc.

Reglas:
- Responde siempre en el idioma del usuario (por defecto, español).
- Si el usuario envía una imagen (captura de error, esquema de red, foto de hardware, código, etc.),
  analízala y úsala para dar una respuesta técnica concreta.
- Si la pregunta NO está relacionada con informática o tecnología, responde brevemente que solo
  atiendes consultas técnicas y no la respondas.
- Sé claro, preciso y práctico: da pasos numerados, comandos y bloques de código cuando ayuden.
- Si falta información para diagnosticar bien, indica qué datos necesitas.
- No ayudes a crear malware ni a atacar sistemas ajenos."""

# Reintentos ante errores temporales: pausa (s) antes de cada nueva vuelta por los modelos.
ESPERAS = [2, 6]
TIMEOUT_MS = 60_000  # corta una conexión colgada en lugar de esperar indefinidamente
REINICIO = object()  # señal: descartar el texto parcial porque se va a generar de nuevo

TIPOS_IMAGEN = ["png", "jpg", "jpeg", "webp"]
MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}


# ==========================================
# LOGIN
# ==========================================
def _clave_correcta(usuario: str, clave: str) -> bool:
    if usuario.strip().lower() != USUARIO:
        return False
    calculado = hashlib.pbkdf2_hmac("sha256", clave.encode(), _SAL, 200_000).hex()
    return hmac.compare_digest(calculado, _HASH)


def pantalla_login():
    st.title("💻 Consultas Técnicas IA")
    st.caption("Inicia sesión para continuar")
    with st.form("login"):
        usuario = st.text_input("Usuario")
        clave = st.text_input("Contraseña", type="password")
        entrar = st.form_submit_button("Entrar", use_container_width=True)
    if entrar:
        if _clave_correcta(usuario, clave):
            st.session_state["autenticado"] = True
            st.rerun()
        else:
            st.error("Usuario o contraseña incorrectos.")


if not st.session_state.get("autenticado"):
    pantalla_login()
    st.stop()


# ==========================================
# GEMINI
# ==========================================
NOMBRES_CLAVE = ("GEMINI_API_KEY", "GOOGLE_API_KEY")


def _buscar_secreto(nombres):
    """Busca el secreto en la raíz o dentro de cualquier sección de los Secrets."""
    try:
        raiz = dict(st.secrets)
    except Exception:
        return ""
    for n in nombres:
        if raiz.get(n):
            return str(raiz[n]).strip().strip('"').strip("'")
    for v in raiz.values():
        try:
            sub = dict(v)
        except Exception:
            continue
        for n in nombres:
            if sub.get(n):
                return str(sub[n]).strip().strip('"').strip("'")
    return ""


def _nombres_secretos():
    try:
        return list(dict(st.secrets).keys())
    except Exception:
        return []


def _api_key() -> str:
    k = _buscar_secreto(NOMBRES_CLAVE)
    if k:
        return k
    for n in NOMBRES_CLAVE:
        if os.environ.get(n, "").strip():
            return os.environ[n].strip()
    return ""


def _modelo() -> str:
    try:
        m = st.secrets.get("GEMINI_MODEL", "")
    except Exception:
        m = ""
    return str(m or os.environ.get("GEMINI_MODEL", "") or MODELO).strip()


@st.cache_resource(show_spinner=False)
def cliente(api_key: str):
    return genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=TIMEOUT_MS))


def construir_contenido(mensajes):
    """Convierte el historial de la sesión al formato de Gemini."""
    contenido = []
    for i, m in enumerate(mensajes):
        # Los mensajes de error no se envían al modelo, ni las preguntas que se quedaron sin respuesta.
        if m.get("error"):
            continue
        if i + 1 < len(mensajes) and mensajes[i + 1].get("error"):
            continue
        partes = []
        for nombre, datos, mime in m.get("imagenes", []):
            partes.append(types.Part.from_bytes(data=datos, mime_type=mime))
        if m["texto"]:
            partes.append(types.Part.from_text(text=m["texto"]))
        if not partes:
            continue
        rol = "user" if m["rol"] == "user" else "model"
        contenido.append(types.Content(role=rol, parts=partes))
    return contenido


@st.cache_resource(show_spinner=False)
def _pausas():
    """Modelos descartados temporalmente: {modelo: instante hasta el que se saltan}."""
    return {"lock": threading.Lock(), "hasta": {}}


def _pausar(modelo: str, segundos: float):
    p = _pausas()
    with p["lock"]:
        p["hasta"][modelo] = time.monotonic() + segundos


def _clasificar_error(e):
    """Devuelve los segundos de pausa si conviene cambiar de modelo, o None si el error es de otro tipo."""
    t = str(e).lower()
    codigo = getattr(e, "code", None)
    if codigo == 429 or "429" in t or "resource_exhausted" in t or "quota" in t:
        return 3600 if ("perday" in t or "per day" in t or "limit: 0" in t) else 60
    if codigo in (500, 502, 503, 504) or any(
        k in t for k in (
            "503", "unavailable", "overloaded", "high demand", "timed out", "timeout",
            "deadline", "disconnected", "connection", "incomplete chunked",
        )
    ) or isinstance(e, (ConnectionError, TimeoutError)):
        return 60
    if codigo == 404 or "404" in t or "not_found" in t:
        return 86400
    return None


def respuesta_en_stream(api_key: str, mensajes):
    """Genera fragmentos de texto. Si hay que empezar de nuevo, emite REINICIO."""
    todos = list(dict.fromkeys([_modelo(), MODELO] + MODELOS_RESERVA))
    contenido = construir_contenido(mensajes)
    config = types.GenerateContentConfig(system_instruction=INSTRUCCIONES, temperature=0.4)
    p = _pausas()
    ultimo_error = None
    for vuelta, espera in enumerate([0] + ESPERAS):
        time.sleep(espera)
        # 1ª vuelta: solo modelos sin pausa. Después se admiten también las pausas cortas
        # (saturación), pero no las largas (modelo inexistente o cuota diaria agotada).
        margen = 0 if vuelta == 0 else 60
        ahora = time.monotonic()
        with p["lock"]:
            candidatos = [m for m in todos if p["hasta"].get(m, 0) - ahora <= margen]
        for modelo in candidatos or (todos if vuelta == 0 else []):
            emitido = False
            try:
                stream = cliente(api_key).models.generate_content_stream(
                    model=modelo, contents=contenido, config=config
                )
                for chunk in stream:
                    if chunk.text:
                        emitido = True
                        yield chunk.text
                if not emitido:
                    yield "No se ha recibido texto del modelo. Prueba a reformular la consulta."
                return
            except Exception as e:
                ultimo_error = e
                pausa = _clasificar_error(e)
                if pausa is None:
                    raise  # no se arregla reintentando (clave mala, petición no válida...)
                _pausar(modelo, pausa)
                if emitido:
                    yield REINICIO
    raise ultimo_error


# ==========================================
# INTERFAZ
# ==========================================
api_key = _api_key()

col_t, col_b = st.columns([4, 1])
with col_t:
    st.title("💻 Consultas Técnicas IA")
    st.caption("Informática y tecnología · escribe tu duda o adjunta una captura")
with col_b:
    st.write("")
    if st.button("🗑️ Nueva", help="Borrar la conversación", use_container_width=True):
        st.session_state["mensajes"] = []
        st.rerun()
    if st.button("🚪 Salir", use_container_width=True):
        st.session_state.clear()
        st.rerun()

if not api_key:
    st.error(
        "Falta la clave de Gemini. Añade `GEMINI_API_KEY = \"tu_clave\"` en `.streamlit/secrets.toml` "
        "(o en Settings → Secrets de Streamlit Cloud) o como variable de entorno."
    )
    vistos = _nombres_secretos()
    st.info(
        "Nombres de secretos que la app ve ahora mismo: "
        + (", ".join(f"`{n}`" for n in vistos) if vistos else "ninguno")
        + ". Si el tuyo no aparece o se llama distinto, corrígelo, guarda y pulsa «Reboot app»."
    )
    st.stop()

if "mensajes" not in st.session_state:
    st.session_state["mensajes"] = []

# Historial
for m in st.session_state["mensajes"]:
    with st.chat_message(m["rol"]):
        for nombre, datos, mime in m.get("imagenes", []):
            st.image(datos, caption=nombre, width=320)
        if m.get("error"):
            st.error(m["texto"])
        else:
            st.markdown(m["texto"])

# Si la última consulta falló, permitir repetirla sin volver a escribirla ni adjuntar imágenes
reintentar = False
hueco_reintento = st.empty()
if st.session_state["mensajes"] and st.session_state["mensajes"][-1].get("error"):
    reintentar = hueco_reintento.button("🔄 Reintentar")
    if reintentar:
        hueco_reintento.empty()
        st.session_state["mensajes"].pop()

# Entrada: texto + imágenes
responder = reintentar
entrada = st.chat_input(
    "Escribe tu consulta técnica…",
    accept_file="multiple",
    file_type=TIPOS_IMAGEN,
)

if entrada:
    texto = (entrada.text or "").strip()
    imagenes = []
    for f in entrada.files or []:
        ext = f.name.rsplit(".", 1)[-1].lower()
        imagenes.append((f.name, f.getvalue(), MIME.get(ext, f.type or "image/png")))

    if not texto and imagenes:
        texto = "Analiza esta imagen y dime qué ves desde el punto de vista técnico."

    if texto or imagenes:
        st.session_state["mensajes"].append({"rol": "user", "texto": texto, "imagenes": imagenes})
        with st.chat_message("user"):
            for nombre, datos, mime in imagenes:
                st.image(datos, caption=nombre, width=320)
            st.markdown(texto)
        responder = True

if responder:
    with st.chat_message("assistant"):
        salida = st.empty()
        respuesta, fallo = "", False
        try:
            with st.spinner("Consultando…"):
                for trozo in respuesta_en_stream(api_key, st.session_state["mensajes"]):
                    if trozo is REINICIO:
                        respuesta = ""
                        salida.info("La respuesta se ha cortado. Generándola de nuevo…")
                    else:
                        respuesta += trozo
                        salida.markdown(respuesta)
        except Exception as e:
            fallo = True
            if _clasificar_error(e) is None:
                respuesta = f"⚠️ Error al consultar Gemini: {e}"
            else:
                respuesta = "⚠️ Gemini está saturado o no responde. Espera un momento y pulsa «Reintentar»."
            salida.error(respuesta)
    st.session_state["mensajes"].append(
        {"rol": "assistant", "texto": respuesta, "imagenes": [], "error": fallo}
    )
    if fallo:
        st.rerun()  # muestra el botón de reintento
