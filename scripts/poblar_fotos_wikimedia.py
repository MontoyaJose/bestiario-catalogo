#!/usr/bin/env python3
"""
Pobla automáticamente `imagenPortada` en `catalogo_oficial.json` descargando
fotografías e ilustraciones con licencia libre desde Wikipedia / Wikimedia Commons,
optimizadas a WebP liviano (~40-85 KB) dentro de `imagenes/`.

Uso típico desde la raíz del repositorio `bestiario-catalogo`:
    pip install requests pillow
    python scripts/poblar_fotos_wikimedia.py --limite 50
    python scripts/poblar_fotos_wikimedia.py --especie "Panthera onca"
    python scripts/poblar_fotos_wikimedia.py --dry-run --limite 10
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import time
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from PIL import Image, ImageOps

CATALOGO_PATH = Path("catalogo_oficial.json")
IMAGENES_DIR = Path("imagenes")
ATRIBUCION_PATH = IMAGENES_DIR / "ATRIBUCION_WIKIMEDIA.md"

USER_AGENT = "BestiarioCatalogoBot/1.0 (https://github.com/MontoyaJose/bestiario-catalogo; educational Android app)"
TIMEOUT_SEG = 20
MAX_LADO_PX = 960
CALIDAD_WEBP = 82

# Palabras en nombres de archivo de Commons que suelen indicar mapas, diagramas o sellos (no fotos del animal)
PALABRAS_EXCLUIDAS_ARCHIVO = (
    "range",
    "distribution",
    "map",
    "mapa",
    "locator",
    "stamp",
    "sello",
    "coin",
    "moneda",
    "logo",
    "icon",
    "flag",
    "coat_of_arms",
    "escudo",
    "cladogram",
    "diagram",
    "chart",
    "graph",
    "skull_diagram",
    "footprint",
    "huella",
)

LICENCIAS_PERMITIDAS = (
    "cc0",
    "cc-zero",
    "public domain",
    "pd",
    "cc by",
    "cc-by",
    "gfdl",
)


def slug_especie(texto: str) -> str:
    normalizado = unicodedata.normalize("NFKD", texto or "")
    sin_acentos = "".join(c for c in normalizado if not unicodedata.combining(c))
    limpio = re.sub(r"[^a-z0-9]+", "_", sin_acentos.lower()).strip("_")
    return limpio or f"especie_{int(time.time())}"


def limpiar_html(texto: str) -> str:
    sin_tags = re.sub(r"<[^>]+>", "", texto or "")
    return re.sub(r"\s+", " ", sin_tags).strip()


def licencia_es_libre(licencia_corta: str) -> bool:
    if not licencia_corta:
        return False
    low = licencia_corta.lower()
    if "fair use" in low or "non-free" in low or "copyrighted" in low:
        return False
    return any(tok in low for tok in LICENCIAS_PERMITIDAS)


def nombre_archivo_es_valido(titulo_archivo: str) -> bool:
    low = titulo_archivo.lower()
    if not low.endswith((".jpg", ".jpeg", ".png", ".webp")):
        return False
    return not any(p in low for p in PALABRAS_EXCLUIDAS_ARCHIVO)


def consultar_info_archivo_commons(
    session: requests.Session,
    titulo_archivo: str,
) -> dict[str, Any] | None:
    """Obtiene URL de miniatura optimizada (~1000px), licencia y autor desde Commons."""
    titulo = titulo_archivo if titulo_archivo.startswith("File:") else f"File:{titulo_archivo}"
    params = {
        "action": "query",
        "format": "json",
        "titles": titulo,
        "prop": "imageinfo",
        "iiprop": "url|mime|extmetadata",
        "iiurlwidth": 1000,
    }
    resp = session.get("https://commons.wikimedia.org/w/api.php", params=params, timeout=TIMEOUT_SEG)
    resp.raise_for_status()
    pages = resp.json().get("query", {}).get("pages", {})
    for page in pages.values():
        infos = page.get("imageinfo") or []
        if not infos:
            continue
        info = infos[0]
        mime = (info.get("mime") or "").lower()
        if mime not in ("image/jpeg", "image/png", "image/webp"):
            continue
        meta = info.get("extmetadata") or {}
        licencia = limpiar_html((meta.get("LicenseShortName") or {}).get("value", ""))
        if not licencia_es_libre(licencia):
            continue
        autor = limpiar_html((meta.get("Artist") or {}).get("value", "")) or "Autor no especificado"
        url_descarga = info.get("thumburl") or info.get("url")
        url_pagina = info.get("descriptionurl") or f"https://commons.wikimedia.org/wiki/{quote(titulo)}"
        if not url_descarga:
            continue
        return {
            "titulo": titulo,
            "url_descarga": url_descarga,
            "url_pagina": url_pagina,
            "licencia": licencia,
            "autor": autor,
        }
    return None


def buscar_en_wikipedia(
    session: requests.Session,
    nombre_cientifico: str,
    idioma: str = "en",
) -> dict[str, Any] | None:
    """Busca la imagen principal (pageimage) del artículo de Wikipedia por nombre científico."""
    params = {
        "action": "query",
        "format": "json",
        "redirects": 1,
        "titles": nombre_cientifico,
        "prop": "pageimages",
        "piprop": "name",
    }
    url_api = f"https://{idioma}.wikipedia.org/w/api.php"
    resp = session.get(url_api, params=params, timeout=TIMEOUT_SEG)
    resp.raise_for_status()
    pages = resp.json().get("query", {}).get("pages", {})
    for page in pages.values():
        if "missing" in page:
            continue
        nombre_archivo = page.get("pageimage")
        if not nombre_archivo or not nombre_archivo_es_valido(nombre_archivo):
            continue
        info = consultar_info_archivo_commons(session, nombre_archivo)
        if info:
            return info
    return None


def buscar_en_commons(
    session: requests.Session,
    nombre_cientifico: str,
) -> dict[str, Any] | None:
    """Búsqueda de respaldo directamente en el espacio de nombres File: de Wikimedia Commons."""
    params = {
        "action": "query",
        "format": "json",
        "list": "search",
        "srnamespace": 6,
        "srlimit": 6,
        "srsearch": f'"{nombre_cientifico}" filetype:bitmap',
    }
    resp = session.get("https://commons.wikimedia.org/w/api.php", params=params, timeout=TIMEOUT_SEG)
    resp.raise_for_status()
    resultados = resp.json().get("query", {}).get("search", [])
    for item in resultados:
        titulo = item.get("title", "")
        if not nombre_archivo_es_valido(titulo):
            continue
        info = consultar_info_archivo_commons(session, titulo)
        if info:
            return info
    return None


def encontrar_imagen_libre(
    session: requests.Session,
    nombre_cientifico: str,
) -> dict[str, Any] | None:
    for fn in (
        lambda: buscar_en_wikipedia(session, nombre_cientifico, "en"),
        lambda: buscar_en_wikipedia(session, nombre_cientifico, "es"),
        lambda: buscar_en_commons(session, nombre_cientifico),
    ):
        try:
            encontrada = fn()
            if encontrada:
                return encontrada
        except requests.RequestException:
            continue
    return None


def descargar_y_convertir_webp(
    session: requests.Session,
    url_descarga: str,
    destino: Path,
) -> int:
    """Descarga la imagen, corrige orientación EXIF, redimensiona a <=960px y guarda WebP."""
    resp = session.get(url_descarga, timeout=TIMEOUT_SEG)
    resp.raise_for_status()

    with Image.open(io.BytesIO(resp.content)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            fondo = Image.new("RGB", img.size, (245, 245, 242))
            img_rgba = img.convert("RGBA")
            fondo.paste(img_rgba, mask=img_rgba.split()[-1])
            img = fondo
        elif img.mode != "RGB":
            img = img.convert("RGB")

        img.thumbnail((MAX_LADO_PX, MAX_LADO_PX), Image.Resampling.LANCZOS)
        destino.parent.mkdir(parents=True, exist_ok=True)
        img.save(destino, format="WEBP", quality=CALIDAD_WEBP, method=6)

    return destino.stat().st_size


def actualizar_archivo_atribucion(registros: dict[str, dict[str, str]]) -> None:
    if not registros:
        return
    ATRIBUCION_PATH.parent.mkdir(parents=True, exist_ok=True)
    lineas = [
        "# Atribución de Imágenes Libres (Wikimedia Commons)",
        "",
        "Imágenes optimizadas a WebP para el catálogo oficial de **Bestiario**.",
        "",
        "| Archivo | Especie | Licencia | Autor | Fuente |",
        "|---|---|---|---|---|",
    ]
    for archivo in sorted(registros.keys()):
        r = registros[archivo]
        autor = r["autor"].replace("|", "/")
        licencia = r["licencia"].replace("|", "/")
        lineas.append(
            f"| `{archivo}` | *{r['especie']}* | {licencia} | {autor} | [Wikimedia]({r['url']}) |"
        )
    ATRIBUCION_PATH.write_text("\n".join(lineas) + "\n", encoding="utf-8")


def cargar_atribuciones_previas() -> dict[str, dict[str, str]]:
    registros: dict[str, dict[str, str]] = {}
    if not ATRIBUCION_PATH.is_file():
        return registros
    patron = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*\*([^*]+)\*\s*\|\s*([^|]+)\|\s*([^|]+)\|\s*\[[^\]]+\]\(([^)]+)\)\s*\|$")
    for linea in ATRIBUCION_PATH.read_text(encoding="utf-8").splitlines():
        m = patron.match(linea.strip())
        if m:
            archivo, especie, licencia, autor, url = m.groups()
            registros[archivo.strip()] = {
                "especie": especie.strip(),
                "licencia": licencia.strip(),
                "autor": autor.strip(),
                "url": url.strip(),
            }
    return registros


def guardar_catalogo(catalogo: dict[str, Any], incrementar_version: bool) -> None:
    if incrementar_version:
        catalogo["version"] = int(catalogo.get("version", 1)) + 1
        catalogo["actualizadoEn"] = date.today().isoformat()
    CATALOGO_PATH.write_text(
        json.dumps(catalogo, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Pobla fotos libres de Wikimedia Commons (WebP) en catalogo_oficial.json"
    )
    parser.add_argument("--limite", type=int, default=0, help="Máximo de especies a procesar (0 = todas las faltantes)")
    parser.add_argument("--pausa", type=float, default=0.6, help="Pausa en segundos entre especies (default: 0.6)")
    parser.add_argument("--guardar-cada", type=int, default=15, help="Guardar progreso cada N imágenes nuevas")
    parser.add_argument("--especie", type=str, default="", help="Procesar solo una especie por nombre científico")
    parser.add_argument("--solo-actuales", action="store_true", help="Procesar solo especies no extintas")
    parser.add_argument("--solo-extintas", action="store_true", help="Procesar solo especies extintas")
    parser.add_argument("--sobrescribir", action="store_true", help="Reemplazar aunque ya tenga imagenPortada")
    parser.add_argument("--dry-run", action="store_true", help="Simular búsqueda sin descargar ni modificar archivos")
    args = parser.parse_args()

    if not CATALOGO_PATH.is_file():
        print(f"[ERROR] No se encontró {CATALOGO_PATH}. Ejecuta este script desde la raíz del repo.", file=sys.stderr)
        return 1

    catalogo = json.loads(CATALOGO_PATH.read_text(encoding="utf-8"))
    especies: list[dict[str, Any]] = catalogo.get("especies", [])
    atribuciones = cargar_atribuciones_previas()

    candidatas: list[dict[str, Any]] = []
    filtro_esp = args.especie.strip().lower()
    for esp in especies:
        sci = (esp.get("nombreCientifico") or "").strip()
        if not sci:
            continue
        if filtro_esp and sci.lower() != filtro_esp:
            continue
        if args.solo_actuales and esp.get("esExtinto", False):
            continue
        if args.solo_extintas and not esp.get("esExtinto", False):
            continue
        if not args.sobrescribir and (esp.get("imagenPortada") or "").strip():
            continue
        candidatas.append(esp)

    if args.limite > 0:
        candidatas = candidatas[: args.limite]

    print(f"Especies candidatas a procesar: {len(candidatas)} (de {len(especies)} totales)")
    if not candidatas:
        print("No hay especies pendientes con los filtros indicados.")
        return 0

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    nuevas = 0
    sin_resultado = 0
    errores = 0
    version_incrementada = False

    for idx, esp in enumerate(candidatas, 1):
        sci = esp["nombreCientifico"].strip()
        comun = esp.get("nombreComun", sci).strip()
        nombre_webp = f"{slug_especie(sci)}_portada.webp"
        destino = IMAGENES_DIR / nombre_webp

        info = encontrar_imagen_libre(session, sci)
        if not info:
            sin_resultado += 1
            print(f"[{idx}/{len(candidatas)}] SIN FOTO LIBRE: {comun} ({sci})")
            time.sleep(args.pausa)
            continue

        if args.dry_run:
            print(f"[{idx}/{len(candidatas)}] OK (dry-run): {comun} -> {info['titulo']} [{info['licencia']}]")
            nuevas += 1
            time.sleep(args.pausa)
            continue

        try:
            bytes_webp = descargar_y_convertir_webp(session, info["url_descarga"], destino)
            esp["imagenPortada"] = nombre_webp
            atribuciones[nombre_webp] = {
                "especie": sci,
                "licencia": info["licencia"],
                "autor": info["autor"],
                "url": info["url_pagina"],
            }
            nuevas += 1
            print(
                f"[{idx}/{len(candidatas)}] OK: {comun} ({sci}) -> {nombre_webp} "
                f"({bytes_webp / 1024:.1f} KB, {info['licencia']})"
            )

            if args.guardar_cada > 0 and nuevas % args.guardar_cada == 0:
                guardar_catalogo(catalogo, incrementar_version=not version_incrementada)
                version_incrementada = True
                actualizar_archivo_atribucion(atribuciones)
                print(f"  [checkpoint] Progreso guardado ({nuevas} fotos nuevas).")
        except Exception as exc:
            errores += 1
            print(f"[{idx}/{len(candidatas)}] ERROR descargando {sci}: {exc}", file=sys.stderr)

        time.sleep(args.pausa)

    if not args.dry_run and nuevas > 0:
        guardar_catalogo(catalogo, incrementar_version=not version_incrementada)
        actualizar_archivo_atribucion(atribuciones)
        print(
            f"\nCompletado: {nuevas} fotos nuevas en {IMAGENES_DIR}/, "
            f"{sin_resultado} sin resultado libre, {errores} errores. "
            f"catalogo_oficial.json ahora en version {catalogo['version']}."
        )
    else:
        print(f"\nResumen: {nuevas} encontradas, {sin_resultado} sin resultado libre, {errores} errores.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())