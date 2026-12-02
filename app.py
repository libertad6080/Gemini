import hashlib
import hmac
import os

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

MODELO = "gemini-2.5-flash"  # se puede cambiar con GEMINI_MODEL en Secrets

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
def _api_key() -> str:
    try:
        k = st.secrets.get("GEMINI_API_KEY", "")
    except Exception:
        k = ""
    return str(k or os.environ.get("GEMINI_API_KEY", "")).strip()


def _modelo() -> str:
    try:
        m = st.secrets.get("GEMINI_MODEL", "")
    except Exception:
        m = ""
    return str(m or os.environ.get("GEMINI_MODEL", "") or MODELO).strip()


@st.cache_resource(show_spinner=False)
def cliente(api_key: str):
    return genai.Client(api_key=api_key)


def construir_contenido(mensajes):
    """Convierte el historial de la sesión al formato de Gemini."""
    contenido = []
    for m in mensajes:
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


def respuesta_en_stream(api_key: str, mensajes):
    stream = cliente(api_key).models.generate_content_stream(
        model=_modelo(),
        contents=construir_contenido(mensajes),
        config=types.GenerateContentConfig(
            system_instruction=INSTRUCCIONES,
            temperature=0.4,
        ),
    )
    for chunk in stream:
        if chunk.text:
            yield chunk.text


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
        "Falta la clave de Gemini. Añade `GEMINI_API_KEY` en `.streamlit/secrets.toml` "
        "(o en Secrets de Streamlit Cloud) o como variable de entorno."
    )
    st.stop()

if "mensajes" not in st.session_state:
    st.session_state["mensajes"] = []

# Historial
for m in st.session_state["mensajes"]:
    with st.chat_message(m["rol"]):
        for nombre, datos, mime in m.get("imagenes", []):
            st.image(datos, caption=nombre, width=320)
        st.markdown(m["texto"])

# Entrada: texto + imágenes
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

        with st.chat_message("assistant"):
            try:
                respuesta = st.write_stream(respuesta_en_stream(api_key, st.session_state["mensajes"]))
            except Exception as e:
                respuesta = f"⚠️ Error al consultar Gemini: {e}"
                st.error(respuesta)
        st.session_state["mensajes"].append({"rol": "assistant", "texto": respuesta, "imagenes": []})
