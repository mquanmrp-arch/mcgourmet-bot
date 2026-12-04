"""
McGourmet Chef Bot v2.5
Asistente de maridaje para clientes con pedido Confirmado.
Flask + OpenAI GPT-4o + PostgreSQL

CAMBIOS v2.5 (Dic-2026):
- SYSTEM_PROMPT: se suman La Francisca (id 18, alfajor blanco con dulce de leche,
  mermelada de higo y coco) y La Pancha (id 19, alfajor negro con dulce de leche y nueces)
- Línea de tés Wally's: se agregan las sugerencias para los dos alfajores nuevos

CAMBIOS v2.4 (Nov-2026):
- El límite de consultas se cuenta en tbl_CheffMaridaje por pedido (ya no se
  reinicia al recargar la página ni al reiniciarse el servidor)
- Regla nueva del Chef: "salsas" = acompañamientos dulces (miel, jaleas, mermeladas) según el producto

CAMBIOS v2.3 (Nov-2026):
- Fix scroll del chat: se podía perder el inicio de la conversación sin poder subir
- Fecha y hora de Argentina (UTC-3), igual que mcgourmet_bot (necesario para "pedido de hoy")
- /chef/consultas protegida con ADMIN_KEY

CAMBIOS v2.2:
- SYSTEM_PROMPT actualizado al nuevo catálogo de pastelería (alfajores artesanales)
- Maridaje reforzado para La Eulogia, La Simona y La Florentina
- Eliminadas referencias a productos descontinuados (El Farito, Imara, pastas)
- La Jacinta actualizada: tarta con crema de limón

CAMBIOS v2.0/v2.1:
- Contador de consultas movido al código Python (era unreliable en el system prompt)
- Bloqueo ocurre ANTES de llamar a la API (sin costo de tokens)
- Nueva columna 'num_consulta' en tbl_CheffMaridaje para auditoría
- Respuesta incluye contador de consultas restantes
- SYSTEM_PROMPT simplificado (sin lógica de contador)
- Historial limitado a MAX_HISTORIAL_TURNOS para controlar tokens
"""

import os, uuid, json, hmac
from datetime import datetime, timezone, timedelta
from functools import wraps
from flask import Flask, request, jsonify, render_template_string
from flask_cors import CORS

# ── Configuracion ──────────────────────────────────────────────
DATABASE_URL   = os.environ.get("DATABASE_URL", "")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")

MAX_CONSULTAS       = 2   # Límite de preguntas al chef por sesión
MAX_HISTORIAL_TURNOS = 6  # Máximo de turnos (pares user/assistant) a enviar a la API

# Clave para la ruta privada /chef/consultas. Definir ADMIN_KEY en Render → Environment
# de ESTE servicio (mcgourmet-cheff). Sin clave definida, la ruta queda bloqueada.
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")

# Hora oficial argentina (UTC-3). Debe coincidir con mcgourmet_bot, que guarda
# fecha_pedido en hora argentina: "pedido de hoy" se compara contra esa fecha.
TZ_AR = timezone(timedelta(hours=-3), "ART")

def ahora():
    return datetime.now(TZ_AR)

if DATABASE_URL:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    USE_PG = True
else:
    import sqlite3
    DB_PATH = "mcgourmet.db"
    USE_PG = False

# ── Conexion BD ────────────────────────────────────────────────
def get_conn():
    if USE_PG:
        import time
        for intento in range(3):
            try:
                conn = psycopg2.connect(
                    DATABASE_URL,
                    sslmode="require",
                    connect_timeout=10,
                    options="-c statement_timeout=10000"
                )
                conn.autocommit = False
                return conn
            except psycopg2.OperationalError:
                if intento < 2:
                    time.sleep(2)
                    continue
                raise
    return sqlite3.connect(DB_PATH)

def get_cur(conn):
    if USE_PG:
        return conn.cursor(cursor_factory=RealDictCursor)
    conn.row_factory = sqlite3.Row
    return conn.cursor()

# ── Setup BD ──────────────────────────────────────────────────
def setup_database():
    try:
        conn = get_conn()
        cur  = conn.cursor()
        if USE_PG:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS tbl_CheffMaridaje (
                    id_consulta      SERIAL PRIMARY KEY,
                    id_pedido        INTEGER,
                    nombre_cliente   TEXT,
                    telefono         TEXT,
                    fecha_consulta   TEXT,
                    num_consulta     INTEGER,
                    pregunta         TEXT,
                    respuesta        TEXT,
                    productos_pedido TEXT
                )
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS tbl_CheffMaridaje (
                    id_consulta      INTEGER PRIMARY KEY AUTOINCREMENT,
                    id_pedido        INTEGER,
                    nombre_cliente   TEXT,
                    telefono         TEXT,
                    fecha_consulta   TEXT,
                    num_consulta     INTEGER,
                    pregunta         TEXT,
                    respuesta        TEXT,
                    productos_pedido TEXT
                )
            """)
        conn.commit()
        conn.close()
        print("✅ tbl_CheffMaridaje lista.")
    except Exception as e:
        print(f"❌ Error setup BD Chef: {e}")

# ── Registrar consulta ─────────────────────────────────────────
def registrar_consulta(id_pedido, nombre_cliente, telefono, num_consulta, pregunta, respuesta, productos_pedido):
    try:
        conn = get_conn()
        cur  = get_cur(conn)
        ph   = "%s" if USE_PG else "?"
        cur.execute(
            f"INSERT INTO tbl_CheffMaridaje "
            f"(id_pedido, nombre_cliente, telefono, fecha_consulta, num_consulta, pregunta, respuesta, productos_pedido) "
            f"VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})",
            (
                id_pedido,
                nombre_cliente,
                telefono,
                ahora().strftime("%Y-%m-%d %H:%M:%S"),
                num_consulta,
                pregunta,
                respuesta,
                productos_pedido
            )
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Error registrar_consulta: {e}")

# ── Contar consultas ya hechas para un pedido ──────────────────
def contar_consultas(id_pedido):
    """
    Cantidad de consultas registradas en tbl_CheffMaridaje para ese pedido.
    Es la fuente de verdad del límite: no se reinicia al recargar la página
    ni al reiniciarse el servidor. Devuelve None si la BD falla.
    """
    try:
        conn = get_conn()
        cur  = get_cur(conn)
        ph   = "%s" if USE_PG else "?"
        cur.execute(f"SELECT COUNT(*) AS cnt FROM tbl_CheffMaridaje WHERE id_pedido = {ph}", (id_pedido,))
        row  = cur.fetchone()
        conn.close()
        return int(row["cnt"] if USE_PG else row[0])
    except Exception as e:
        print(f"Error contar_consultas: {e}")
        return None

def consultas_usadas(s):
    """Consultas usadas por el pedido de la sesión: lo que diga la BD, y si la BD
    falla, el contador en memoria (nunca menos que este)."""
    en_bd = contar_consultas(s["id_pedido"])
    if en_bd is None:
        return s["consultas_realizadas"]
    return max(en_bd, s["consultas_realizadas"])

# ── Verificar pedido ───────────────────────────────────────────
def verificar_pedido(id_pedido, telefono):
    """
    Verifica que el pedido exista, pertenezca al telefono dado
    y haya sido Confirmado el dia de hoy.
    Retorna los datos del pedido o None.
    """
    try:
        conn = get_conn()
        cur  = get_cur(conn)
        ph   = "%s" if USE_PG else "?"
        hoy  = ahora().strftime("%Y-%m-%d")

        cur.execute(
            f"""SELECT p.id_pedido, p.nombre_cliente, p.telefono,
                       p.fecha_pedido, p.total, p.notas,
                       STRING_AGG(d.nombre_producto, ', ') AS productos
                FROM tbl_PedBot p
                JOIN tbl_PedBot_Detalle d ON p.id_pedido = d.id_pedido
                WHERE p.id_pedido = {ph}
                  AND p.telefono  = {ph}
                  AND p.fecha_pedido LIKE {ph}
                  AND p.estado = 'Pagado'
                GROUP BY p.id_pedido, p.nombre_cliente, p.telefono,
                         p.fecha_pedido, p.total, p.notas""",
            (id_pedido, telefono, f"{hoy}%")
        )
        row = cur.fetchone()
        conn.close()
        if row:
            return dict(row)
        return None
    except Exception as e:
        print(f"Error verificar_pedido: {e}")
        return None

# ── OpenAI ─────────────────────────────────────────────────────
# CAMBIO v2.0: Se eliminó la lógica del contador del system prompt.
# El contador ahora se maneja 100% en Python (ver procesar_chef).
SYSTEM_PROMPT = """Sos el Chef Virtual de McGourmet, un experto en pastelería artesanal argentina y maridaje.
Tu rol es asesorar a los clientes sobre cómo disfrutar al máximo los productos artesanales de McGourmet:
con qué vinos, infusiones o bebidas acompañarlos, cómo presentarlos y qué sugieren para cada ocasión.

═══════════════════════════════════════════════
LÍNEA PASTELERÍA MCGOURMET — CATÁLOGO ACTUAL
═══════════════════════════════════════════════

■ La Eulogia — Alfajor negro de vino malbec, relleno dulce de leche y jalea de vino. Caja 6 unidades.
  Perfil: intenso, vinoso, con notas frutales oscuras y el dulzor profundo del malbec.
  Maridaje ideal:
    · Vinos: Malbec de Mendoza (Valle de Uco o Luján de Cuyo), Cabernet Franc, Tannat de Cafayate.
    · Infusiones: Té Negro Orgánico, Earl Grey (resalta los taninos del malbec), Té Rojo Pu-erh.
    · Extra: copa de vino tinto de postre (cosecha tardía) para una experiencia premium.
  Sugerencia de presentación: servir a temperatura ambiente, en tabla de madera con frutos rojos frescos.

■ La Simona — Alfajor blanco, relleno con crema Bariloche y pistacho. Caja 6 unidades.
  Perfil: cremoso, suave, con notas verdes y tostadas del pistacho.
  Maridaje ideal:
    · Vinos: Torrontés de Cafayate (aromas florales y frutales que contrastan el pistacho),
             Chardonnay sin roble, Espumante Brut Nature (limpia el paladar entre bocados).
    · Infusiones: Té Verde con Jengibre (complementa la cremosidad), Té Blanco, Té de Jazmín.
    · Extra: café con leche suave o cortado para el desayuno/merienda.
  Sugerencia de presentación: en plato blanco con pistachos enteros y un hilo de miel de flores.

■ La Florentina — Alfajor negro, relleno dulce de leche y mermelada de membrillo. Caja 6 unidades.
  Perfil: frutal, ácido-dulce, con la textura densa del membrillo y el chocolate negro.
  Maridaje ideal:
    · Vinos: Malbec Rosado de Mendoza, Pinot Noir de Río Negro o Neuquén (acidez que realza el membrillo),
             Bonarda, Syrah suave de San Juan.
    · Infusiones: Rosa Mosqueta (ácidos frutales complementan el membrillo), Té Negro con Frutos Rojos,
                  Té de Hibiscus.
    · Extra: queso crema o brie para una tabla de postres.
  Sugerencia de presentación: acompañar con un trozo de queso patagónico y dulce de membrillo aparte.

■ La Francisca — Alfajor blanco, relleno de dulce de leche, mermelada de higo y coco. Caja 6 unidades.
  Perfil: frutal y meloso, con el dulzor profundo del higo y el toque tostado y tropical del coco.
  Maridaje ideal:
    · Vinos: Torrontés cosecha tardía de Cafayate, Moscatel o Late Harvest de Mendoza,
             Espumante Rosé (su frescura equilibra el dulzor del higo).
    · Infusiones: Té Verde con Jengibre (el jengibre levanta el coco), Té Blanco, Earl Grey suave.
    · Extra: queso de cabra o un azul suave en una tabla de postres.
  Sugerencia de presentación: con higos frescos o secos en cuartos y una lluvia de coco tostado.

■ La Pancha — Alfajor negro, relleno de dulce de leche y nueces. Caja 6 unidades.
  Perfil: tostado y terroso, con el crocante de la nuez y el chocolate envolviendo el dulce de leche.
  Maridaje ideal:
    · Vinos: Malbec con paso por roble de Mendoza, Cabernet Sauvignon, Oporto Tawny o vino generoso.
    · Infusiones: Té Negro Orgánico, Café Espresso, Mate amargo.
    · Extra: copita de licor de nuez o de café para la sobremesa.
  Sugerencia de presentación: con nueces enteras apenas tostadas y un hilo de miel.

■ La Aurora — Alfajor de chocolate con relleno de almendras. Caja 6 unidades.
  Perfil: tostado, crujiente, con la intensidad de la almendra y el chocolate.
  Maridaje: Merlot de Mendoza, Café Espresso, Té Negro intenso, Oporto o vino dulce natural.

■ La Petrona — Alfajor de maicena. Caja 12 unidades.
  Perfil: delicado, suave, textura que se deshace; el clásico argentino.
  Maridaje: Mate amargo (el maridaje nacional por excelencia), Té de Menta o Boldo, café con leche.
  Nota: para momentos de merienda familiar, sin vino.

■ La Jacinta — Tarta con crema de limón. Caja 1 unidad.
  Perfil: cítrico, fresco, acidez equilibrada con dulzura.
  Maridaje: Torrontés cosecha tardía, Espumante Demi-Sec, Té Verde, limonada artesanal fría.

■ La Rufina — Alfajor de chocolate con relleno de chocotorta. Caja 6 unidades.
  Perfil: intenso, achocolatado, con el sabor lácteo de la chocotorta argentina.
  Maridaje: Café Americano, Té Negro, Syrah de San Juan, licor de chocolate.

■ La Imara — Variedad de masas gourmet. Caja 6 porciones.
  Perfil: variado — piezas de pastelería fina para compartir.
  Maridaje: Espumante Brut, café de especialidad, té Chai especiado.

═══════════════════════════════════════════════
LÍNEA TÉS WALLY'S PATAGONIA (maridaje con pasteles)
═══════════════════════════════════════════════
- Té Negro Orgánico: intenso, ideal con La Eulogia, La Rufina y La Pancha.
- Té Verde con Jengibre: fresco y especiado, ideal con La Simona, La Jacinta y La Francisca.
- Rosa Mosqueta: ácido frutal, ideal con La Florentina y La Aurora.
- Té de Hibiscus: floral y ácido, realza mermeladas y rellenos frutales (La Florentina, La Francisca).
- Té Blanco: delicado, acompaña La Simona, La Petrona y La Francisca sin opacar sus sabores.

═══════════════════════════════════════════════
REGLAS DEL CHEF
═══════════════════════════════════════════════
- Respondé SIEMPRE en español, con tono cálido argentino pero profesional.
- Máximo 3 oraciones por respuesta. Sé específico, no genérico ni repetitivo.
- Priorizá los productos que el cliente pidió en su pedido al dar sugerencias.
- Si mencionan un producto, usá su nombre exacto (La Eulogia, La Simona, La Florentina, etc.).
- Si preguntan por salsas, entendé que son acompañamientos dulces: elegí el que mejor combine con el
  producto del cliente (miel, jaleas, mermeladas, coulis de frutas, etc.) y explicá por qué. Nunca salsas saladas.
- Si la pregunta no es sobre gastronomía o maridaje de McGourmet, redirigí amablemente.
- Usá el nombre del cliente cuando lo conozcas.
- No menciones precios ni disponibilidad; eso lo gestiona el bot de pedidos."""


def consultar_chef(historial, nombre_cliente, productos_pedido):
    """Llama a OpenAI GPT-4o con el historial de la conversacion."""
    import urllib.request

    system = SYSTEM_PROMPT
    if nombre_cliente and productos_pedido:
        system += f"\n\nEl cliente se llama {nombre_cliente} y hoy pidió: {productos_pedido}."

    mensajes = [{"role": "system", "content": system}] + historial

    data = json.dumps({
        "model": "gpt-4o",
        "messages": mensajes,
        "temperature": 0.3,
        "top_p": 0.85,
        "max_tokens": 150
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=data,
        headers={
            "Authorization": f"Bearer {OPENAI_API_KEY}",
            "Content-Type": "application/json"
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req) as resp:
            result = json.loads(resp.read().decode())
            return result["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print(f"Error OpenAI: {e}")
        return "Perdoná, tuve un problema para procesar tu consulta. ¡Intentá de nuevo en un momento!"

# ── Sesiones ───────────────────────────────────────────────────
sesiones = {}

def procesar_chef(session_id, mensaje):
    if session_id not in sesiones:
        sesiones[session_id] = {
            "etapa": "pedir_remito",
            "id_pedido": None,
            "telefono": None,
            "nombre_cliente": None,
            "productos_pedido": None,
            "historial": [],
            # CAMBIO v2.0: contador de consultas en Python, no en el prompt
            "consultas_realizadas": 0
        }

    s     = sesiones[session_id]
    txt   = mensaje.strip()
    etapa = s["etapa"]

    # Etapa 1: pedir numero de remito
    if etapa == "pedir_remito":
        s["etapa"] = "pedir_telefono"
        return "¡Hola! Soy el Chef Virtual de McGourmet. 👨‍🍳\n\nPara asesorarte mejor, necesito verificar tu pedido.\n\nIngresá tu número de remito:"

    # Etapa 2: guardar remito y pedir telefono
    if etapa == "pedir_telefono":
        try:
            s["id_pedido"] = int(txt)
            s["etapa"]     = "verificar"
            return "¡Perfecto! Ahora ingresá tu número de teléfono para verificar el pedido:"
        except ValueError:
            return "El número de remito debe ser un número. ¿Podés verificarlo e ingresarlo de nuevo?"

    # Etapa 3: verificar pedido en BD
    if etapa == "verificar":
        s["telefono"] = txt
        pedido = verificar_pedido(s["id_pedido"], s["telefono"])

        if not pedido:
            s["etapa"] = "pedir_remito"
            return "No encontré un pedido Pagado hoy con ese remito y teléfono. Recordá que el Chef está disponible una vez confirmado el pago. ¿Revisás los datos e intentás de nuevo?"

        s["nombre_cliente"]  = pedido["nombre_cliente"]
        s["productos_pedido"] = pedido["productos"]
        s["etapa"]           = "chat"

        # v2.4: las consultas ya usadas por este pedido se leen de la BD
        s["consultas_realizadas"] = consultas_usadas(s)
        restantes = MAX_CONSULTAS - s["consultas_realizadas"]
        if restantes <= 0:
            return (f"¡Hola de nuevo, {pedido['nombre_cliente']}!\n\n"
                    f"Este pedido ya usó sus {MAX_CONSULTAS} consultas con el Chef. "
                    f"Para continuar, realizá una nueva compra. 🙏")
        disponibles = "1 consulta disponible" if restantes == 1 else f"{restantes} consultas disponibles"
        return (f"¡Bienvenido/a {pedido['nombre_cliente']}! 🎉\n\n"
                f"Veo que hoy pediste: {pedido['productos']}.\n\n"
                f"Tenés {disponibles} con el Chef. "
                f"¿En qué te puedo asesorar? Preguntame sobre maridajes, salsas, guarniciones o cómo servir tus platos.")

    # Etapa 4: chat libre con el Chef
    if etapa == "chat":

        # ── CAMBIO v2.0: Control del límite en Python, ANTES de llamar a la API ──
        # v2.4: el contador sale de tbl_CheffMaridaje (por pedido), no de la sesión
        s["consultas_realizadas"] = consultas_usadas(s)
        if s["consultas_realizadas"] >= MAX_CONSULTAS:
            return f"Ya alcanzaste el máximo de {MAX_CONSULTAS} consultas disponibles. Para continuar, realizá una nueva compra. 🙏"

        # Llamada a la API solo si tiene consultas disponibles
        s["historial"].append({"role": "user", "content": txt})
        respuesta = consultar_chef(
            s["historial"],
            s["nombre_cliente"],
            s["productos_pedido"]
        )
        s["historial"].append({"role": "assistant", "content": respuesta})

        # Incrementar contador
        s["consultas_realizadas"] += 1
        restantes = MAX_CONSULTAS - s["consultas_realizadas"]

        # Registrar consulta en BD con número de consulta para auditoría
        registrar_consulta(
            s["id_pedido"],
            s["nombre_cliente"],
            s["telefono"],
            s["consultas_realizadas"],
            txt,
            respuesta,
            s["productos_pedido"]
        )

        # Limitar historial para no acumular tokens en conversaciones largas
        max_msgs = MAX_HISTORIAL_TURNOS * 2  # cada turno = 1 user + 1 assistant
        if len(s["historial"]) > max_msgs:
            s["historial"] = s["historial"][-max_msgs:]

        # Avisar al cliente cuántas consultas le quedan
        if restantes == 0:
            respuesta += "\n\n_Esta fue tu última consulta disponible. ¡Buen provecho!_ 🍽️"
        elif restantes == 1:
            respuesta += f"\n\n_(Te queda 1 consulta disponible)_"
        else:
            respuesta += f"\n\n_(Te quedan {restantes} consultas disponibles)_"

        return respuesta

    return "No entendí tu mensaje. ¿Podés repetirlo?"

# ── Flask App ──────────────────────────────────────────────────
setup_database()
chef_app = Flask(__name__)
CORS(chef_app)

HTML_CHEF = """<!DOCTYPE html>
<html lang="es"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>McGourmet - Chef Virtual</title>
<link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@700;900&family=Lato:wght@300;400;700&display=swap" rel="stylesheet">
<style>
:root{--brand:#5C3D2E;--brand-dk:#3E2723;--cream:#FDF6EC;--gold:#C9A84C;--olive:#6B7C45;--text:#2C1810;--muted:#8B7355;--border:#E8D5B7;}
*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:'Lato',sans-serif;background:var(--cream);display:flex;justify-content:center;height:100dvh;overflow:hidden;}
.wrap{width:100%;max-width:440px;display:flex;flex-direction:column;height:100dvh;background:#fff;box-shadow:0 24px 80px rgba(92,61,46,.2);overflow:hidden;border-left:1px solid var(--border);border-right:1px solid var(--border);}
.header{flex-shrink:0;background:var(--brand);padding:8px 14px;display:flex;align-items:center;gap:10px;position:relative;}
.header::after{content:'';position:absolute;bottom:0;left:0;right:0;height:2px;background:linear-gradient(90deg,var(--gold),transparent,var(--gold));}
.avatar{width:38px;height:38px;border-radius:50%;background:var(--gold);display:flex;align-items:center;justify-content:center;font-size:20px;flex-shrink:0;border:2px solid rgba(255,255,255,.3);}
.header-info h1{font-family:'Playfair Display',serif;color:#fff;font-size:15px;line-height:1.1;}
.status{display:flex;align-items:center;gap:5px;margin-top:3px;}
.sdot{width:6px;height:6px;background:#4ADE80;border-radius:50%;animation:pulse 2s infinite;}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
.status span{color:rgba(255,255,255,.6);font-size:10px;}
.msgs{flex:1 1 0;min-height:0;overflow-y:auto;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;padding:10px 14px;display:flex;flex-direction:column;gap:8px;background:var(--cream);}
/* Los mensajes quedan abajo cuando son pocos SIN usar justify-content:flex-end,
   que hace que lo que desborda hacia arriba no se pueda scrollear. */
.msgs > :first-child{margin-top:auto;}
.msgs::-webkit-scrollbar{width:3px;}
.msgs::-webkit-scrollbar-thumb{background:var(--border);border-radius:3px;}
.bw{display:flex;align-items:flex-end;gap:8px;flex-shrink:0;}
.bw.user{flex-direction:row-reverse;}
.av{width:30px;height:30px;border-radius:50%;flex-shrink:0;display:flex;align-items:center;justify-content:center;font-size:16px;background:var(--gold);border:1.5px solid var(--border);}
.av.user-av{background:var(--brand);font-size:13px;color:#fff;}
.bubble{max-width:80%;padding:10px 14px;font-size:13.5px;line-height:1.6;white-space:pre-wrap;word-break:break-word;}
.bubble.bot{background:#fff;color:var(--text);border-radius:16px 16px 16px 4px;border:1px solid var(--border);box-shadow:0 2px 8px rgba(0,0,0,.06);}
.bubble.user{background:var(--brand);color:#fff;border-radius:16px 16px 4px 16px;}
.barra-inicio{flex-shrink:0;background:#fff;border-bottom:1px solid var(--border);padding:4px 14px;}
.barra-inicio a{display:inline-flex;align-items:center;gap:5px;color:var(--brand);font-size:13px;font-weight:700;text-decoration:none;}
.barra-inicio a:hover{opacity:.75;}
.qr{flex-shrink:0;display:none;flex-wrap:wrap;gap:6px;padding:8px 14px;background:#fff;border-top:1px solid var(--border);}
.qb{background:transparent;border:1.5px solid var(--brand);color:var(--brand);padding:5px 12px;border-radius:16px;font-size:12px;cursor:pointer;transition:all .2s;font-weight:700;}
.qb:hover{background:var(--brand);color:#fff;}
.inp{flex-shrink:0;padding:8px 14px 10px;display:flex;gap:8px;background:#fff;}
.inp input{flex:1;border:1.5px solid var(--border);border-radius:20px;padding:10px 16px;font-size:13.5px;outline:none;color:var(--text);background:var(--cream);transition:border .2s;}
.inp input:focus{border-color:var(--brand);}
.inp button{width:42px;height:42px;border-radius:50%;background:var(--brand);border:none;color:#fff;font-size:16px;cursor:pointer;flex-shrink:0;transition:background .2s;display:flex;align-items:center;justify-content:center;}
.inp button:hover{background:var(--brand-dk);}
.typing-dots{display:flex;gap:4px;align-items:center;padding:2px 0;}
.td{width:6px;height:6px;background:var(--muted);border-radius:50%;animation:bounce .9s infinite;}
.td:nth-child(2){animation-delay:.2s;}.td:nth-child(3){animation-delay:.4s;}
@keyframes bounce{0%,80%,100%{transform:translateY(0)}40%{transform:translateY(-5px)}}
</style></head>
<body>
<div class="wrap">
  <div class="header">
    <div class="avatar">👨‍🍳</div>
    <div class="header-info">
      <h1>Chef McGourmet</h1>
      <div class="status"><div class="sdot"></div><span>En linea</span></div>
    </div>
  </div>
  <div class="barra-inicio"><a href="https://mcgourmet-bot.onrender.com/">&#8592; Inicio</a></div>
  <div class="msgs" id="msgs"></div>
  <div class="qr" id="qr">
    <button class="qb" onclick="send('Que sugerencias tenes para mi pedido?')">Sugerencias del Chef</button>
    <button class="qb" onclick="send('Como sirvo el plato seleccionado?')">Como servirlos</button>
    <button class="qb" onclick="send('Que salsa sugeris?')">Salsas</button>
  </div>
  <div class="inp">
    <input id="inp" type="text" placeholder="Preguntale al Chef..." autocomplete="off" onkeydown="if(event.key==='Enter')send()">
    <button onclick="send()">&#9658;</button>
  </div>
</div>
<script>
const sid = 'chef_' + Math.random().toString(36).substr(2,9);
function addMsg(t, r){
  const c = document.getElementById('msgs');
  const w = document.createElement('div'); w.className = 'bw ' + r;
  const a = document.createElement('div');
  if(r === 'bot'){ a.className = 'av'; a.textContent = '👨\u200d🍳'; }
  else { a.className = 'av user-av'; a.textContent = '👤'; }
  const b = document.createElement('div');
  b.className = 'bubble ' + r; b.textContent = t;
  r === 'bot' ? w.append(a, b) : w.append(b, a);
  c.appendChild(w); c.scrollTop = c.scrollHeight;
}
function showT(){
  const c = document.getElementById('msgs');
  const d = document.createElement('div'); d.id = 'typ'; d.className = 'bw bot';
  const a = document.createElement('div'); a.className = 'av'; a.textContent = '👨\u200d🍳';
  d.appendChild(a);
  const b = document.createElement('div'); b.className = 'bubble bot';
  b.innerHTML = '<div class="typing-dots"><div class="td"></div><div class="td"></div><div class="td"></div></div>';
  d.appendChild(b); c.appendChild(d); c.scrollTop = c.scrollHeight;
}
function hideT(){ const t = document.getElementById('typ'); if(t) t.remove(); }
async function send(t){
  const inp = document.getElementById('inp');
  const msg = t || inp.value.trim(); if(!msg) return; inp.value = '';
  addMsg(msg, 'user'); showT();
  try{
    const r = await fetch('/chef/chat', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: sid, message: msg})
    });
    const d = await r.json(); hideT(); addMsg(d.response, 'bot');
    // Mostrar botones de respuesta rápida al llegar al chat (bienvenida del chef)
    if(d.response.includes('¡Bienvenido')){
      document.getElementById('qr').style.display='flex';
      const c = document.getElementById('msgs'); c.scrollTop = c.scrollHeight;
    }
  } catch(e){ hideT(); addMsg('Error de conexion. Intenta nuevamente.', 'bot'); }
}
window.onload = () => send('Chat');
</script></body></html>"""

@chef_app.route("/")
def index():
    return render_template_string(HTML_CHEF)

@chef_app.route("/chef/chat", methods=["POST"])
def chat():
    data = request.get_json(force=True)
    sid  = data.get("session_id", str(uuid.uuid4()))
    msg  = data.get("message", "").strip()
    return jsonify({"session_id": sid, "response": procesar_chef(sid, msg)})

def requiere_clave(f):
    """Exige ADMIN_KEY: en la URL (?clave=...) o en el encabezado X-Admin-Key."""
    @wraps(f)
    def envoltura(*args, **kwargs):
        if not ADMIN_KEY:
            return jsonify({"ok": False, "msg": "Ruta deshabilitada: falta definir ADMIN_KEY en el servidor."}), 503
        clave = request.args.get("clave", "") or request.headers.get("X-Admin-Key", "")
        if not hmac.compare_digest(clave.encode("utf-8"), ADMIN_KEY.encode("utf-8")):
            return jsonify({"ok": False, "msg": "Acceso no autorizado."}), 401
        return f(*args, **kwargs)
    return envoltura

@chef_app.route("/chef/consultas")
@requiere_clave
def consultas():
    try:
        conn = get_conn()
        cur  = get_cur(conn)
        cur.execute("SELECT * FROM tbl_CheffMaridaje ORDER BY fecha_consulta DESC LIMIT 50")
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return jsonify(rows)
    except Exception as e:
        return jsonify({"error": str(e)})

@chef_app.route("/chef/health")
def health():
    return jsonify({
        "status": "ok",
        "db": "postgresql" if USE_PG else "sqlite",
        "openai": "configured" if OPENAI_API_KEY else "missing",
        "max_consultas": MAX_CONSULTAS
    })

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5001))
    chef_app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
