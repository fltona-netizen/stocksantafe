import io
import json
import os
import re
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

# ---------------- Configuración ----------------
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

# IDs de chats/grupos autorizados separados por coma (ej: "-1001234567890")
ALLOWED_CHAT_IDS_RAW = os.environ.get("ALLOWED_CHAT_IDS", "").strip()
ALLOWED_CHAT_IDS = {
    int(x.strip()) for x in ALLOWED_CHAT_IDS_RAW.split(",") if x.strip()
}

TZ_AR = timezone(timedelta(hours=-3))  # Santa Fe, Argentina
API_BASE = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

STOCK_FILE = Path("stock.json")
MOV_FILE = Path("movimientos.json")
ESTADO_FILE = Path("estado.json")


# ---------------- Utilidades de archivos ----------------
def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def now_ar_str() -> str:
    return datetime.now(TZ_AR).strftime("%Y-%m-%d %H:%M:%S")


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip().replace(",", ".")))
    except (ValueError, TypeError):
        return default


def plural_unidad(unidad: str, cantidad: int) -> str:
    u = unidad.strip().upper()
    if cantidad == 1:
        return u
    if u.endswith("S"):
        return u
    return f"{u}S"


# ---------------- API de Telegram (HTTP directo) ----------------
def tg_get_updates(offset: int) -> list[dict[str, Any]]:
    params = {"timeout": 0, "allowed_updates": ["message"]}
    if offset > 0:
        params["offset"] = offset
    r = requests.get(f"{API_BASE}/getUpdates", params=params, timeout=20)
    r.raise_for_status()
    data = r.json()
    return data.get("result", []) if data.get("ok") else []


def tg_send_message(chat_id: int, text: str, parse_mode: str | None = "Markdown") -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    r = requests.post(f"{API_BASE}/sendMessage", json=payload, timeout=20)
    if not r.ok and parse_mode:
        payload.pop("parse_mode", None)
        requests.post(f"{API_BASE}/sendMessage", json=payload, timeout=20)


def tg_send_photo(chat_id: int, img_buf: io.BytesIO, filename: str, caption: str) -> None:
    img_buf.seek(0)
    files = {"photo": (filename, img_buf, "image/png")}
    data = {"chat_id": str(chat_id), "caption": caption}
    r = requests.post(f"{API_BASE}/sendPhoto", data=data, files=files, timeout=30)
    r.raise_for_status()


def tg_send_document(chat_id: int, pdf_buf: io.BytesIO, filename: str, caption: str) -> None:
    pdf_buf.seek(0)
    files = {"document": (filename, pdf_buf, "application/pdf")}
    data = {"chat_id": str(chat_id), "caption": caption}
    r = requests.post(f"{API_BASE}/sendDocument", data=data, files=files, timeout=30)
    r.raise_for_status()


def tg_download_file(file_id: str) -> bytes:
    r = requests.get(f"{API_BASE}/getFile", params={"file_id": file_id}, timeout=20)
    r.raise_for_status()
    file_path = r.json()["result"]["file_path"]
    file_url = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}"
    dl = requests.get(file_url, timeout=30)
    dl.raise_for_status()
    return dl.content


# ---------------- Helpers de negocio ----------------
def is_authorized(chat_id: int) -> bool:
    return bool(ALLOWED_CHAT_IDS) and chat_id in ALLOWED_CHAT_IDS


def user_label(message: dict[str, Any]) -> str:
    u = message.get("from", {})
    if u.get("username"):
        return f"@{u['username']}"
    full = " ".join(x for x in [u.get("first_name", ""), u.get("last_name", "")] if x).strip()
    return full or str(u.get("id", "desconocido"))


def find_product_direct(stock: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    q = query.strip().upper()
    for r in stock:
        if r["codigo"].upper() == q:
            return r
    return None


def catalog_prompt_block(stock: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"- {r['codigo']} | {r['marca']} | {r['producto']} | {r['unidad']} | stock_actual={r['actual']}"
        for r in stock
    )


def parse_json_from_text(text: str) -> Any:
    text = text.strip()
    match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if match:
        text = match.group(1).strip()
    return json.loads(text)


def match_command_with_gemini(stock: list[dict[str, Any]], raw_text: str) -> tuple[str | None, int | None]:
    if not GEMINI_API_KEY:
        return None, None
    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = f"""Sos un asistente de control de stock.
Catálogo oficial:
{catalog_prompt_block(stock)}

Texto del usuario: "{raw_text}"

Identificá el ÚNICO producto del catálogo al que se refiere y la cantidad entera positiva.
Respondé únicamente JSON válido:
{{"codigo": "PA18", "cantidad": 2}}
Si no podés identificarlo con seguridad, devolvé:
{{"codigo": null, "cantidad": null}}"""

    resp = client.models.generate_content(model=GEMINI_MODEL, contents=prompt)
    data = parse_json_from_text(resp.text or "{}")
    codigo = str(data["codigo"]).strip().upper() if data.get("codigo") else None
    cantidad = to_int(data.get("cantidad"), default=0) if data.get("cantidad") is not None else None
    return codigo, cantidad


def parse_photo_with_gemini(
    stock: list[dict[str, Any]], image_bytes: bytes, mime_type: str, modo: str
) -> list[dict[str, Any]]:
    if not GEMINI_API_KEY:
        raise RuntimeError("Falta configurar GEMINI_API_KEY en los Secrets de GitHub.")
    client = genai.Client(api_key=GEMINI_API_KEY)

    instruccion = {
        "venta": "Cada cantidad detectada representa unidades VENDIDAS / SALIDAS a RESTAR.",
        "compra": "Cada cantidad detectada representa unidades COMPRADAS / ENTRADAS a SUMAR.",
        "inventario": "Cada cantidad detectada representa el STOCK TOTAL ACTUAL escrito en la planilla (reemplazar).",
    }[modo]

    prompt = f"""Sos un asistente experto en leer planillas manuscritas, notas de pedido y remitos de un depósito.
Catálogo oficial (usá SOLO estos códigos exactos):
{catalog_prompt_block(stock)}

Modo: {modo.upper()}.
{instruccion}

Reglas:
- Si una celda está vacía o ilegible, NO la inventes ni la incluyas.
- Solo incluí productos cuya cantidad numérica sea clara y visible.
- Devolvé ÚNICAMENTE un JSON válido (lista de objetos), sin texto extra:
[{{"codigo": "FB1", "cantidad": 2}}, {{"codigo": "PA18", "cantidad": 1}}]"""

    resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            prompt,
        ],
    )
    data = parse_json_from_text(resp.text or "[]")
    if not isinstance(data, list):
        return []
    valid_codes = {r["codigo"].upper() for r in stock}
    clean = []
    for item in data:
        cod = str(item.get("codigo", "")).strip().upper()
        cant = to_int(item.get("cantidad"), default=-1)
        if cod in valid_codes and cant >= 0:
            if modo != "inventario" and cant == 0:
                continue
            clean.append({"codigo": cod, "cantidad": cant})
    return clean


def apply_changes(
    stock: list[dict[str, Any]],
    movimientos: list[dict[str, Any]],
    items: list[dict[str, Any]],
    modo: str,
    usuario: str,
    origen: str,
) -> tuple[list[str], list[str]]:
    by_code = {r["codigo"].upper(): r for r in stock}
    fecha = now_ar_str()
    resumen = []
    alertas = []

    for item in items:
        r = by_code[item["codigo"].upper()]
        cant = item["cantidad"]
        anterior = to_int(r["actual"])
        if modo == "venta":
            nuevo = max(0, anterior - cant)
            tipo = "VENTA"
            detalle = f"-{cant}"
        elif modo == "compra":
            nuevo = anterior + cant
            tipo = "COMPRA"
            detalle = f"+{cant}"
        else:
            nuevo = cant
            tipo = "INVENTARIO"
            detalle = f"= {cant}"

        r["actual"] = nuevo
        movimientos.append(
            {
                "fecha": fecha,
                "usuario": usuario,
                "tipo": tipo,
                "codigo": r["codigo"],
                "producto": r["producto"],
                "cantidad": cant,
                "stock_anterior": anterior,
                "stock_nuevo": nuevo,
                "origen": origen,
            }
        )
        resumen.append(
            f"• `{r['codigo']}` ({r['marca']} {r['producto']}): {anterior} → *{nuevo}* ({detalle})"
        )
        minimo = to_int(r.get("minimo", 4), default=4)
        if nuevo == 0:
            alertas.append(
                f"🔴 SIN STOCK: `{r['codigo']}` {r['marca']} {r['producto']} (0 {r['unidad'].lower()})"
            )
        elif nuevo <= minimo:
            alertas.append(
                f"🟡 STOCK BAJO: `{r['codigo']}` {r['marca']} {r['producto']} (quedan {nuevo} {plural_unidad(r['unidad'], nuevo).lower()})"
            )

    return resumen, alertas


# ---------------- Tarjeta visual PNG para /stock ----------------
def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def build_stock_card_png(stock: list[dict[str, Any]]) -> io.BytesIO:
    """Genera una tarjeta visual apaisada (2 columnas, más ancha que alta) con pastillas de color y resumen."""
    W = 1880
    OUTER_PAD = 30
    INNER_PAD = 28
    COLS = 2
    COL_GAP = 22
    ROW_H = 74
    ROW_GAP = 9
    HEADER_H = 128

    f_title = _load_font(40, bold=True)
    f_sub = _load_font(21, bold=False)
    f_prod = _load_font(20, bold=True)
    f_meta = _load_font(17, bold=False)
    f_badge = _load_font(19, bold=True)
    f_sec = _load_font(22, bold=True)
    f_sum_b = _load_font(19, bold=True)
    f_sum = _load_font(18, bold=False)

    BG_PAGE = "#F8FAFC"
    BG_CARD = "#FFFFFF"
    BORDER_CARD = "#CBD5E1"
    HEADER_DARK = "#111B2E"
    TEXT_DARK = "#0F172A"
    TEXT_MUTED = "#64748B"
    ROW_BG = "#F8FAFC"
    ROW_BORDER = "#E2E8F0"
    SUMMARY_BG = "#F1F5F9"
    BADGE_RED = "#DC2626"      # 0 -> Sin stock
    BADGE_AMBER = "#D97706"    # 1 a 4 -> Reponer
    BADGE_TEAL = "#0F766E"     # > 4 -> OK

    sin_stock = [r for r in stock if to_int(r["actual"]) == 0]
    bajos = [
        r for r in stock
        if 0 < to_int(r["actual"]) <= to_int(r.get("minimo", 4), 4)
    ]
    ok_items = [
        r for r in stock
        if to_int(r["actual"]) > to_int(r.get("minimo", 4), 4)
    ]

    def fmt_codes(items: list[dict[str, Any]]) -> str:
        if not items:
            return "Ninguno."
        return ", ".join(
            f"{r['codigo']} ({to_int(r['actual'])})" for r in items
        )

    def fmt_detailed(items: list[dict[str, Any]]) -> str:
        if not items:
            return "Ninguno."
        parts = []
        for r in items:
            p = r["producto"].replace("MEMBRANA CINTA AUTOADH.", "Cinta").replace("MEMB. CINTA AUTOADH.", "Cinta")
            parts.append(f"{r['codigo']}: {p} ({to_int(r['actual'])})")
        return "  ·  ".join(parts)

    n_rows = (len(stock) + COLS - 1) // COLS
    grid_h = n_rows * ROW_H + max(0, n_rows - 1) * ROW_GAP

    summary_cards = [
        ("Sin stock (0)", f"{len(sin_stock)} productos", fmt_detailed(sin_stock), BADGE_RED, "#FEF2F2", "#FECACA"),
        ("Stock bajo (1 a 4)", f"{len(bajos)} productos", fmt_detailed(bajos), BADGE_AMBER, "#FFFBEB", "#FDE68A"),
        ("Stock en orden (> 4)", f"{len(ok_items)} productos", f"Códigos cubiertos: {fmt_codes(ok_items)}", BADGE_TEAL, "#F0FDFA", "#99F6E4"),
    ]

    # Medir altura del bloque de resumen horizontal (3 tarjetas lado a lado)
    inner_w = W - OUTER_PAD * 2 - INNER_PAD * 2
    sum_gap = 18
    sum_card_w = (inner_w - sum_gap * 2) // 3
    wrap_chars = 46

    max_lines = 1
    wrapped_cards = []
    for title_c, count_c, body_c, accent_c, bg_c, bd_c in summary_cards:
        lines = textwrap.wrap(body_c, width=wrap_chars)
        max_lines = max(max_lines, len(lines))
        wrapped_cards.append((title_c, count_c, lines, accent_c, bg_c, bd_c))

    SUM_BOX_H = 56 + 64 + max_lines * 24 + 28
    CARD_H = HEADER_H + 22 + grid_h + 22 + SUM_BOX_H + 24
    H = CARD_H + OUTER_PAD * 2

    img = Image.new("RGB", (W, H), BG_PAGE)
    draw = ImageDraw.Draw(img)

    # Contenedor principal
    draw.rounded_rectangle(
        [OUTER_PAD, OUTER_PAD, W - OUTER_PAD, H - OUTER_PAD],
        radius=26,
        fill=BG_CARD,
        outline=BORDER_CARD,
        width=2,
    )

    # Encabezado oscuro
    draw.rounded_rectangle(
        [OUTER_PAD, OUTER_PAD, W - OUTER_PAD, OUTER_PAD + HEADER_H],
        radius=26,
        fill=HEADER_DARK,
    )
    draw.rectangle(
        [OUTER_PAD, OUTER_PAD + HEADER_H - 26, W - OUTER_PAD, OUTER_PAD + HEADER_H],
        fill=HEADER_DARK,
    )

    fecha_txt = datetime.now(TZ_AR).strftime("%d/%m/%Y %H:%M hs AR")
    draw.text((OUTER_PAD + 34, OUTER_PAD + 28), "Estado de stock diario", font=f_title, fill="#FFFFFF")
    draw.text(
        (OUTER_PAD + 34, OUTER_PAD + 82),
        f"Depósito Santa Fe  ·  {fecha_txt}  ·  {len(stock)} productos  ·  {len(sin_stock)} sin stock  ·  {len(bajos)} en alerta",
        font=f_sub,
        fill="#CBD5E1",
    )

    # Grilla de 2 columnas
    col_w = (inner_w - COL_GAP * (COLS - 1)) // COLS
    x0 = OUTER_PAD + INNER_PAD
    y0 = OUTER_PAD + HEADER_H + 22

    for i, r in enumerate(stock):
        col = i // n_rows
        row = i % n_rows
        rx1 = x0 + col * (col_w + COL_GAP)
        ry1 = y0 + row * (ROW_H + ROW_GAP)
        rx2 = rx1 + col_w
        ry2 = ry1 + ROW_H

        actual = to_int(r["actual"])
        minimo = to_int(r.get("minimo", 4), 4)
        u_txt = plural_unidad(r["unidad"], actual)

        if actual == 0:
            badge_color = BADGE_RED
            badge_text = "0 · SIN STOCK"
            row_tint = "#FEF2F2"
            row_border = "#FECACA"
        elif actual <= minimo:
            badge_color = BADGE_AMBER
            badge_text = f"{actual} {u_txt} · REPONER"
            row_tint = "#FFFBEB"
            row_border = "#FDE68A"
        else:
            badge_color = BADGE_TEAL
            badge_text = f"{actual} {u_txt}"
            row_tint = ROW_BG
            row_border = ROW_BORDER

        draw.rounded_rectangle([rx1, ry1, rx2, ry2], radius=12, fill=row_tint, outline=row_border, width=2)

        bbox = draw.textbbox((0, 0), badge_text, font=f_badge)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        badge_w = max(185, tw + 36)
        badge_h = 44
        bx2 = rx2 - 14
        bx1 = bx2 - badge_w
        by1 = ry1 + (ROW_H - badge_h) // 2
        by2 = by1 + badge_h
        draw.rounded_rectangle([bx1, by1, bx2, by2], radius=10, fill=badge_color)
        draw.text(
            (bx1 + (badge_w - tw) // 2, by1 + (badge_h - th) // 2 - 2),
            badge_text,
            font=f_badge,
            fill="#FFFFFF",
        )

        prod_disp = (
            r["producto"]
            .replace("MEMBRANA CINTA AUTOADH.", "CINTA AUTOADH.")
            .replace("MEMB. CINTA AUTOADH.", "CINTA AUTOADH.")
        )
        marca_disp = r["marca"].title()
        titulo_prod = prod_disp if prod_disp.lower().startswith(marca_disp.lower()) else f"{marca_disp} — {prod_disp}"
        max_title_w = bx1 - (rx1 + 18) - 14
        while draw.textbbox((0, 0), titulo_prod, font=f_prod)[2] > max_title_w and len(titulo_prod) > 10:
            titulo_prod = titulo_prod[:-4] + "..."

        draw.text((rx1 + 18, ry1 + 13), titulo_prod, font=f_prod, fill=TEXT_DARK)
        draw.text(
            (rx1 + 18, ry1 + 42),
            f"Código: {r['codigo']}  ·  Unidad: {r['unidad'].title()}  ·  Alerta: ≤ {minimo}",
            font=f_meta,
            fill=TEXT_MUTED,
        )

    # Resumen inferior en 3 tarjetas horizontales
    sy1 = y0 + grid_h + 22
    sy2 = sy1 + SUM_BOX_H
    draw.rounded_rectangle([x0, sy1, x0 + inner_w, sy2], radius=16, fill=SUMMARY_BG, outline=ROW_BORDER, width=2)
    draw.text((x0 + 22, sy1 + 16), "Resumen de alertas", font=f_sec, fill=TEXT_DARK)

    cy1 = sy1 + 54
    cy2 = sy2 - 18
    for idx, (title_c, count_c, lines, accent_c, bg_c, bd_c) in enumerate(wrapped_cards):
        cx1 = x0 + 18 + idx * (sum_card_w + sum_gap)
        cx2 = cx1 + sum_card_w if idx < 2 else x0 + inner_w - 18
        draw.rounded_rectangle([cx1, cy1, cx2, cy2], radius=12, fill=bg_c, outline=bd_c, width=2)
        draw.ellipse([cx1 + 16, cy1 + 18, cx1 + 28, cy1 + 30], fill=accent_c)
        draw.text((cx1 + 38, cy1 + 12), f"{title_c} — {count_c}", font=f_sum_b, fill=TEXT_DARK)
        ly = cy1 + 44
        for line in lines:
            draw.text((cx1 + 18, ly), line, font=f_sum, fill="#334155")
            ly += 24

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


# ---------------- Generación de PDF (comando /pdf) ----------------
def build_stock_pdf(stock: list[dict[str, Any]]) -> io.BytesIO:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=1.2 * cm,
        rightMargin=1.2 * cm,
        topMargin=1.4 * cm,
        bottomMargin=1.2 * cm,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "TitleStyle",
        parent=styles["Heading1"],
        fontSize=15,
        leading=18,
        textColor=colors.HexColor("#1E293B"),
        spaceAfter=4,
    )
    sub_style = ParagraphStyle(
        "SubStyle",
        parent=styles["Normal"],
        fontSize=9,
        textColor=colors.HexColor("#64748B"),
        spaceAfter=10,
    )

    fecha_txt = datetime.now(TZ_AR).strftime("%d/%m/%Y %H:%M hs")
    bajos = sum(1 for r in stock if to_int(r["actual"]) <= to_int(r.get("minimo", 4), 4))

    story = [
        Paragraph("STOCK DEPÓSITO SANTA FE", title_style),
        Paragraph(
            f"Actualizado: {fecha_txt}  |  Total productos: {len(stock)}  |  En alerta (≤ mínimo): {bajos}",
            sub_style,
        ),
    ]

    data = [["Cód.", "Marca / Categoría", "Producto", "Unidad", "Actual", "Mín."]]
    row_styles = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#111B2E")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 9),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (3, 0), (5, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
        ("FONTSIZE", (0, 1), (-1, -1), 8.5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]

    for idx, r in enumerate(stock, start=1):
        actual = to_int(r["actual"])
        minimo = to_int(r.get("minimo", 4), 4)
        data.append(
            [r["codigo"], r["marca"], r["producto"], r["unidad"], str(actual), str(minimo)]
        )
        if actual == 0:
            row_styles.append(("BACKGROUND", (0, idx), (-1, idx), colors.HexColor("#FEE2E2")))
            row_styles.append(("TEXTCOLOR", (4, idx), (4, idx), colors.HexColor("#B91C1C")))
            row_styles.append(("FONTNAME", (4, idx), (4, idx), "Helvetica-Bold"))
        elif actual <= minimo:
            row_styles.append(("BACKGROUND", (0, idx), (-1, idx), colors.HexColor("#FEF3C7")))
            row_styles.append(("TEXTCOLOR", (4, idx), (4, idx), colors.HexColor("#B45309")))
            row_styles.append(("FONTNAME", (4, idx), (4, idx), "Helvetica-Bold"))
        elif idx % 2 == 0:
            row_styles.append(("BACKGROUND", (0, idx), (-1, idx), colors.HexColor("#F8FAFC")))

    table = Table(
        data,
        colWidths=[1.5 * cm, 3.6 * cm, 8.2 * cm, 2.0 * cm, 1.7 * cm, 1.5 * cm],
        repeatRows=1,
    )
    table.setStyle(TableStyle(row_styles))
    story.append(table)
    story.append(Spacer(1, 0.4 * cm))
    story.append(
        Paragraph(
            "Referencias: Rojo = sin stock (0)  |  Amarillo = stock bajo (1 a 4).",
            sub_style,
        )
    )
    doc.build(story)
    buf.seek(0)
    return buf


# ---------------- Procesamiento de cada mensaje ----------------
def process_message(
    msg: dict[str, Any],
    stock: list[dict[str, Any]],
    movimientos: list[dict[str, Any]],
    estado: dict[str, Any],
) -> bool:
    chat_id = msg.get("chat", {}).get("id")
    if chat_id is None:
        return False

    text = (msg.get("text") or "").strip()
    caption = (msg.get("caption") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    args_text = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""

    if cmd == "/chatid":
        tg_send_message(chat_id, f"El chat_id de este chat es:\n`{chat_id}`")
        return False

    if not is_authorized(chat_id):
        return False

    changed = False
    usuario = user_label(msg)
    pending_ops = estado.setdefault("pending_ops", {})
    chat_key = str(chat_id)

    if cmd in ("/start", "/ayuda", "/help"):
        tg_send_message(
            chat_id,
            "*Bot de Stock - Depósito Santa Fe*\n\n"
            "• `/stock` — tarjeta visual ejecutiva (0 en rojo, 1–4 en amarillo)\n"
            "• `/pdf` — planilla completa en PDF imprimible\n"
            "• `/bajo` — lista rápida de productos en 0 o 1–4\n"
            "• `/venta <código o nombre> <cant>` — ej: `/venta PA18 2`\n"
            "• `/compra <código o nombre> <cant>` — ej: `/compra FB3 5`\n"
            "• `/deshacer` — revierte la última venta, compra o carga de foto\n"
            "• *Foto* con texto `venta`, `compra` o `inventario` → vista previa para confirmar con `/ok` o `/cancelar`",
        )
        return False

    if cmd == "/stock":
        img_buf = build_stock_card_png(stock)
        fecha_arch = datetime.now(TZ_AR).strftime("%Y-%m-%d_%H%M")
        tg_send_photo(
            chat_id,
            img_buf,
            f"stock_santa_fe_{fecha_arch}.png",
            "📋 Estado de stock diario",
        )
        return False

    if cmd == "/pdf":
        pdf_buf = build_stock_pdf(stock)
        fecha_arch = datetime.now(TZ_AR).strftime("%Y-%m-%d_%H%M")
        tg_send_document(
            chat_id,
            pdf_buf,
            f"stock_santa_fe_{fecha_arch}.pdf",
            f"Stock actualizado en PDF ({len(stock)} productos).",
        )
        return False

    if cmd == "/bajo":
        bajos = [r for r in stock if to_int(r["actual"]) <= to_int(r.get("minimo", 4), 4)]
        if not bajos:
            tg_send_message(chat_id, "Todo el stock está en orden (ningún producto en 4 o menos).")
        else:
            lines = ["*Productos sin stock o con 4 o menos:*"]
            for r in bajos:
                actual = to_int(r["actual"])
                icono = "🔴" if actual == 0 else "🟡"
                lines.append(
                    f"{icono} `{r['codigo']}` {r['marca']} {r['producto']}: *{actual}* {plural_unidad(r['unidad'], actual).lower()}"
                )
            tg_send_message(chat_id, "\n".join(lines))
        return False

    if cmd in ("/venta", "/compra"):
        modo = cmd[1:]
        if not args_text:
            tg_send_message(chat_id, f"Uso: `/{modo} <código o nombre> <cantidad>`\nEjemplo: `/{modo} PA18 2`")
            return False

        codigo, cantidad = None, None
        parts = args_text.split()
        if len(parts) == 2 and parts[1].isdigit():
            found = find_product_direct(stock, parts[0])
            if found:
                codigo = found["codigo"]
                cantidad = int(parts[1])

        if not codigo or not cantidad:
            codigo, cantidad = match_command_with_gemini(stock, args_text)

        if not codigo or not cantidad or cantidad <= 0 or not find_product_direct(stock, codigo):
            tg_send_message(chat_id, "No pude identificar el producto o la cantidad. Probá con el código (ej. `PA18 2`).")
            return False

        resumen, alertas = apply_changes(
            stock, movimientos, [{"codigo": codigo, "cantidad": cantidad}], modo, usuario, "comando"
        )
        out = f"*Registrado ({modo.upper()}):*\n" + "\n".join(resumen)
        if alertas:
            out += "\n\n*Alertas:*\n" + "\n".join(alertas)
        tg_send_message(chat_id, out)
        return True

    if cmd == "/ok":
        op = pending_ops.pop(chat_key, None)
        if not op:
            tg_send_message(chat_id, "No hay ninguna operación pendiente para confirmar.")
            return False
        resumen, alertas = apply_changes(
            stock, movimientos, op["items"], op["modo"], op["usuario"], "foto"
        )
        out = f"*Aplicado ({op['modo'].upper()} desde foto):*\n" + "\n".join(resumen)
        if alertas:
            out += "\n\n*Alertas:*\n" + "\n".join(alertas)
        tg_send_message(chat_id, out)
        return True

    if cmd == "/cancelar":
        if pending_ops.pop(chat_key, None):
            tg_send_message(chat_id, "Operación pendiente cancelada. No se modificó el stock.")
            return True
        tg_send_message(chat_id, "No había nada pendiente para cancelar.")
        return False

    if cmd in ("/deshacer", "/dehacer"):
        if not movimientos:
            tg_send_message(chat_id, "No hay movimientos registrados para deshacer.")
            return False

        last_fecha = movimientos[-1].get("fecha")
        a_revertir = [m for m in movimientos if m.get("fecha") == last_fecha]
        by_code = {r["codigo"].upper(): r for r in stock}

        # Verificar que todos los ítems del último lote puedan revertirse
        cambios = []
        for m in a_revertir:
            cod = str(m.get("codigo", "")).upper()
            if cod not in by_code:
                continue
            r = by_code[cod]
            actual_ahora = to_int(r["actual"])
            if "stock_anterior" in m:
                restaurado = to_int(m["stock_anterior"])
            elif m.get("tipo") == "VENTA":
                restaurado = to_int(m.get("stock_nuevo")) + to_int(m.get("cantidad"))
            elif m.get("tipo") == "COMPRA":
                restaurado = max(0, to_int(m.get("stock_nuevo")) - to_int(m.get("cantidad")))
            else:
                tg_send_message(
                    chat_id,
                    "El último movimiento es un inventario antiguo sin stock previo guardado; no se puede deshacer automáticamente.",
                )
                return False
            cambios.append((r, actual_ahora, restaurado, m))

        if not cambios:
            tg_send_message(chat_id, "No encontré productos válidos para revertir en el último movimiento.")
            return False

        lines = [f"*Deshecho ({cambios[0][3].get('tipo', 'MOV')}, {last_fecha}):*"]
        for r, antes, restaurado, m in cambios:
            r["actual"] = restaurado
            lines.append(
                f"• `{r['codigo']}` ({r['marca']} {r['producto']}): {antes} → *{restaurado}*"
            )

        movimientos[:] = [m for m in movimientos if m.get("fecha") != last_fecha]
        tg_send_message(chat_id, "\n".join(lines))
        return True

    if msg.get("photo"):
        cap = caption.lower()
        if any(w in cap for w in ("inventario", "total", "planilla")):
            modo = "inventario"
        elif any(w in cap for w in ("compra", "ingreso", "entrada")):
            modo = "compra"
        elif any(w in cap for w in ("venta", "salida")):
            modo = "venta"
        else:
            tg_send_message(
                chat_id,
                "Para saber qué hacer con la foto, reenviala poniendo en el texto: `venta`, `compra` o `inventario`.",
            )
            return False

        try:
            photo_id = msg["photo"][-1]["file_id"]
            img_bytes = tg_download_file(photo_id)
            items = parse_photo_with_gemini(stock, img_bytes, "image/jpeg", modo)
            if not items:
                tg_send_message(chat_id, "No pude leer cantidades claras. Probá con una foto más nítida o de frente.")
                return False

            by_code = {r["codigo"].upper(): r for r in stock}
            pending_ops[chat_key] = {"modo": modo, "items": items, "usuario": usuario}
            lines = [f"*Vista previa ({modo.upper()} desde foto):*"]
            for it in items:
                r = by_code[it["codigo"].upper()]
                act = to_int(r["actual"])
                if modo == "venta":
                    lines.append(f"• `{r['codigo']}` ({r['marca']} {r['producto']}): -{it['cantidad']} (de {act} a {max(0, act - it['cantidad'])})")
                elif modo == "compra":
                    lines.append(f"• `{r['codigo']}` ({r['marca']} {r['producto']}): +{it['cantidad']} (de {act} a {act + it['cantidad']})")
                else:
                    lines.append(f"• `{r['codigo']}` ({r['marca']} {r['producto']}): {act} → {it['cantidad']}")
            lines.append("\nRespondé `/ok` para aplicar o `/cancelar` para descartar.")
            tg_send_message(chat_id, "\n".join(lines))
            changed = True
        except Exception as e:
            tg_send_message(chat_id, f"Error al procesar la foto: {e}")

    return changed


def main() -> None:
    stock = load_json(STOCK_FILE, [])
    movimientos = load_json(MOV_FILE, [])
    estado = load_json(ESTADO_FILE, {"last_update_id": 0, "pending_ops": {}})

    offset = int(estado.get("last_update_id", 0)) + 1 if estado.get("last_update_id", 0) else 0
    updates = tg_get_updates(offset)
    if not updates:
        print("Sin mensajes nuevos.")
        return

    stock_changed = False
    max_update_id = int(estado.get("last_update_id", 0))

    for upd in updates:
        uid = int(upd["update_id"])
        if uid > max_update_id:
            max_update_id = uid
        msg = upd.get("message")
        if msg:
            if process_message(msg, stock, movimientos, estado):
                stock_changed = True

    estado["last_update_id"] = max_update_id
    save_json(ESTADO_FILE, estado)
    if stock_changed:
        save_json(STOCK_FILE, stock)
        save_json(MOV_FILE, movimientos)
    print(f"Procesados {len(updates)} mensajes. last_update_id={max_update_id}")


if __name__ == "__main__":
    main()